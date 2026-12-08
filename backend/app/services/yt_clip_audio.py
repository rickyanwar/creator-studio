"""Mode 7 clip audio pipeline: transcript segmentation, translation, TTS placement, ducking, and numpy mixing."""

from __future__ import annotations

import json
import logging
import math
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.services import gptcli_client, news_copywriter
from app.services.prompt_polish import PolishUnavailable
from app.services.video_captions import _NOISE_RE
from app.services.voiceover_providers import VoiceoverProvider, get_provider, resolve_voice
from app.services.yt_transcript import Word

logger = logging.getLogger(__name__)

SR = 48000
MAX_TEMPO = 1.3
PAUSE_S = 0.45
TARGET_CHUNK_S = 15.0
MAX_CHUNK_S = 25.0
MIN_CHUNK_S = 3.0
MAX_CHUNKS = 40
EARLY_START_S = 0.8
MAX_WORDS_PER_S = 4.5
ORIGINAL_LOW_GAIN = 0.15
DUCK_GAIN = 0.35
DUCK_DOWN_S = 0.2
DUCK_UP_S = 0.4
TRANSLATE_THREAD = "news-copy-ytdub"
TTS_STYLE = "Read this as a natural, conversational sports interview answer at a brisk, lively pace with clear diction"


@dataclass(frozen=True)
class Segment:
    """Clip-relative speech segment in seconds."""

    start: float
    end: float
    text: str


class VoiceoverError(RuntimeError):
    """Voice-over translation, synthesis, or audio rendering failure."""


@dataclass(frozen=True)
class ClipAudio:
    """Rendered clip audio WAV and optional translated caption words."""

    wav_path: Path
    caption_words: list | None
    tts_calls: int


def _split_long_chunk(cur: list[Word], nxt: Word) -> tuple[list[Word], list[Word]]:
    """Split `cur` at the largest >= 0.2 s gap in its last ~40% if valid, else before `nxt`."""
    if len(cur) < 2 or (nxt.start - cur[-1].end) >= PAUSE_S:
        return cur, [nxt]
    cutoff = cur[0].start + 0.6 * (cur[-1].end - cur[0].start)
    candidates = [
        (cur[i].start - cur[i - 1].end, i)
        for i in range(1, len(cur))
        if cur[i].start >= cutoff
        and (cur[i].start - cur[i - 1].end) >= 0.2
        and (nxt.end - cur[i].start) <= MAX_CHUNK_S
    ]
    if not candidates:
        return cur, [nxt]
    _, split_idx = max(candidates, key=lambda item: item[0])
    return cur[:split_idx], [*cur[split_idx:], nxt]


def _merge_short_chunks(segs: list[Segment]) -> list[Segment]:
    """Merge chunks shorter than MIN_CHUNK_S into the smaller-gap neighbour when <= MAX_CHUNK_S."""
    merged = list(segs)
    while len(merged) > 1:
        candidates: list[tuple[float, int, int]] = []
        for i, seg in enumerate(merged):
            if seg.end - seg.start >= MIN_CHUNK_S:
                continue
            if i > 0 and seg.end - merged[i - 1].start <= MAX_CHUNK_S:
                candidates.append((seg.start - merged[i - 1].end, i - 1, i))
            if i + 1 < len(merged) and merged[i + 1].end - seg.start <= MAX_CHUNK_S:
                candidates.append((merged[i + 1].start - seg.end, i, i + 1))
        if not candidates:
            break
        _, left_idx, right_idx = min(candidates, key=lambda c: c[0])
        left, right = merged[left_idx], merged[right_idx]
        text = " ".join(part for part in (left.text, right.text) if part).strip()
        merged[left_idx : right_idx + 1] = [Segment(start=left.start, end=right.end, text=text)]
    return merged


def segments_from_words(words: list[Word], clip_start: float, clip_end: float) -> list[Segment]:
    """Group source words inside [clip_start, clip_end) into balanced clip-relative chunks."""
    inside = [
        w for w in words
        if clip_start <= w.start < clip_end
        and (text := (w.text or "").strip())
        and not _NOISE_RE.match(text)
    ]
    if not inside:
        return []
    groups: list[list[Word]] = []
    cur: list[Word] = []
    for w in inside:
        if not cur:
            cur.append(w)
            continue
        gap = w.start - cur[-1].end
        cur_dur = cur[-1].end - cur[0].start
        if (gap >= PAUSE_S and cur_dur >= TARGET_CHUNK_S * 0.5) or (gap >= 0.2 and cur_dur >= TARGET_CHUNK_S):
            groups.append(cur)
            cur = [w]
        elif (w.end - cur[0].start) > MAX_CHUNK_S:
            finished, cur = _split_long_chunk(cur, w)
            groups.append(finished)
        else:
            cur.append(w)
    if cur:
        groups.append(cur)
    segs = [
        Segment(
            start=group[0].start - clip_start,
            end=group[-1].end - clip_start,
            text=" ".join(word.text.strip() for word in group).strip(),
        )
        for group in groups
    ]
    merged = _merge_short_chunks(segs)
    if len(merged) > MAX_CHUNKS:
        raise VoiceoverError("clip too long for voice-over")
    return merged


def _translation_prompt(segments: list[Segment], language: str) -> str:
    payload = json.dumps(
        [{"id": i, "text": seg.text} for i, seg in enumerate(segments, 1)],
        ensure_ascii=False,
    )
    n = len(segments)
    return (
        f"Translate each of the {n} speech segments below faithfully into {language}.\n"
        "Rules:\n"
        "- Translate accurately and completely. Never shorten, summarize, omit details, or paraphrase.\n"
        "- Use natural spoken phrasing suitable for dubbing, about the same speaking length as the source; keep every fact, name and number; never summarize or drop content.\n"
        "- Keep all names, numbers, and team names intact.\n"
        f'- Return ONLY valid JSON {{"segments": [{{"id": 1, "text": "..."}}, ...]}} with exactly {n} objects, one object per id (same ids 1..{n}), never merging or splitting segments.\n'
        "- Do not include extra commentary outside the JSON object.\n\n"
        f"Segments:\n{payload}"
    )


def _parse_translation(text: str, n: int) -> list[str]:
    """Extract the outermost JSON object and require n translated segments (id/text objects or strings)."""
    if not isinstance(text, str):
        raise ValueError("translation output must be a string")
    lo = text.find("{")
    hi = text.rfind("}")
    if lo == -1 or hi <= lo:
        raise ValueError("no JSON object found in translation output")
    data = json.loads(text[lo : hi + 1])
    if not isinstance(data, dict):
        raise ValueError("translation JSON must be an object")
    items = data.get("segments")
    if not isinstance(items, list) or len(items) != n:
        raise ValueError(f"expected {n} translated segments, got {len(items) if isinstance(items, list) else type(items).__name__}")
    if all(isinstance(item, dict) for item in items):
        by_id: dict[int, str] = {}
        for item in items:
            seg_id = item.get("id")
            if not isinstance(seg_id, int) or isinstance(seg_id, bool) or not (1 <= seg_id <= n):
                raise ValueError(f"invalid segment id {seg_id!r}: expected integer 1..{n}")
            if seg_id in by_id:
                raise ValueError(f"duplicate segment id: {seg_id}")
            seg_text = item.get("text")
            if not isinstance(seg_text, str) or not seg_text.strip():
                raise ValueError(f"translated segment {seg_id} text must be a non-empty string")
            by_id[seg_id] = seg_text.strip()
        missing = [i for i in range(1, n + 1) if i not in by_id]
        if missing:
            raise ValueError(f"missing segment ids: {missing}")
        return [by_id[i] for i in range(1, n + 1)]
    if all(isinstance(item, str) for item in items):
        out: list[str] = []
        for item in items:
            if not item.strip():
                raise ValueError("translated segment must be a non-empty string")
            out.append(item.strip())
        return out
    raise ValueError("translated segments must be objects with id/text or non-empty strings")


def translate_segments(db, segments: list[Segment], language: str, fanpage) -> list[Segment]:
    """Translate segment texts into `language` while keeping original start/end timings."""
    if language == "source" or not segments:
        return list(segments)
    prompt = _translation_prompt(segments, language)
    n = len(segments)
    try:
        endpoint = gptcli_client.get_news_copy_endpoint(db)
    except AttributeError:
        if db is not None:
            raise
        endpoint = None
    if endpoint is not None:
        try:
            reply = gptcli_client.generate_text(endpoint, prompt, news_thread=TRANSLATE_THREAD, max_wait_s=240)
            texts = _parse_translation(getattr(reply, "text", None), n)
            return [Segment(start=seg.start, end=seg.end, text=t) for seg, t in zip(segments, texts)]
        except (PolishUnavailable, ValueError) as exc:
            logger.warning("ChatGPT Free translation failed, falling back to 9Router: %s", exc)
    try:
        texts, _ = news_copywriter._generate_with_fallback(
            prompt,
            lambda raw: _parse_translation(raw, n),
            None,
            context="yt_clip_translate",
            fanpage_id=getattr(fanpage, "id", None),
        )
    except Exception as exc:
        raise VoiceoverError("translation failed") from exc
    return [Segment(start=seg.start, end=seg.end, text=t) for seg, t in zip(segments, texts)]


def _wav_to_pcm(wav_bytes: bytes, tempo: float, workdir: Path, name: str) -> np.ndarray:
    """Resample WAV bytes (optionally sped up) to mono float32 at SR and trim outer silence."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    src = workdir / f"{name}.wav"
    dst = workdir / f"{name}_fit.wav"
    src.write_bytes(wav_bytes)
    af = f"atempo={tempo:.3f},aresample={SR}" if tempo > 1.001 else f"aresample={SR}"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-af", af, "-ac", "1", "-t", "60", "-c:a", "pcm_s16le", str(dst)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        with wave.open(str(dst), "rb") as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    except (subprocess.SubprocessError, OSError, wave.Error) as exc:
        raise VoiceoverError(f"audio decode failed: {exc}") from exc
    voiced = np.nonzero(np.abs(pcm) > 400)[0]
    if voiced.size:
        lo = max(0, int(voiced[0]) - int(0.03 * SR))
        hi = min(len(pcm), int(voiced[-1]) + int(0.08 * SR))
        pcm = pcm[lo:hi]
    return (pcm / np.float32(32768.0)).astype(np.float32, copy=False)


def _synthesize_chunk(
    provider: VoiceoverProvider,
    text: str,
    voice: str,
    language_name: str,
    workdir: Path,
    seg_idx: int,
) -> tuple[bytes, np.ndarray, float, int]:
    """Synthesize a chunk once, retrying once if speech rate exceeds MAX_WORDS_PER_S."""
    synth_text = text.rstrip(".") + "."
    word_count = len(text.split())
    calls = 0
    for attempt in range(2):
        try:
            wav_bytes, _ = provider.synthesize(synth_text, voice, TTS_STYLE, language_name)
        except Exception as exc:
            raise VoiceoverError(f"tts failed: {exc}") from exc
        calls += 1
        suffix = "" if attempt == 0 else "_retry"
        raw_pcm = _wav_to_pcm(wav_bytes, 1.0, workdir, f"seg_{seg_idx}{suffix}")
        natural = len(raw_pcm) / SR
        if word_count == 0 or (natural > 0.0 and (word_count / natural) <= MAX_WORDS_PER_S):
            return wav_bytes, raw_pcm, natural, calls
    raise VoiceoverError("tts output truncated")


def build_voice_track(
    segments: list[Segment],
    voice: str,
    language: str,
    clip_len: float,
    workdir: Path,
    provider: VoiceoverProvider,
) -> tuple[np.ndarray, list[Segment], int]:
    """Synthesize and time-place segments into a new mono float32 track."""
    if not segments:
        raise VoiceoverError("no transcript words in clip")
    n_samples = max(0, int(clip_len * SR))
    track = np.zeros(n_samples, dtype=np.float32)
    placed: list[Segment] = []
    cursor = 0.0
    tts_calls = 0
    language_name = "the same language as the text" if language == "source" else language
    for i, seg in enumerate(segments):
        slot_end = segments[i + 1].start if i + 1 < len(segments) else clip_len
        place = max(seg.start - EARLY_START_S, cursor, 0.0)
        avail = max(0.6, slot_end - place)
        wav_bytes, raw_pcm, natural, calls = _synthesize_chunk(
            provider, seg.text, voice, language_name, workdir, i,
        )
        tts_calls += calls
        tempo = min(MAX_TEMPO, natural / avail) if natural > avail else 1.0
        pcm = _wav_to_pcm(wav_bytes, tempo, workdir, f"seg_{i}_fit") if tempo > 1.001 else raw_pcm
        a = max(0, int(place * SR))
        if a < n_samples and len(pcm) > 0:
            b = min(n_samples, a + len(pcm))
            track[a:b] += pcm[: b - a]
        actual_dur = len(pcm) / SR
        placed.append(Segment(start=place, end=place + actual_dur, text=seg.text))
        cursor = place + actual_dur + 0.12
    if any(seg.end > clip_len + 0.3 for seg in placed):
        raise VoiceoverError("voice-over does not fit the clip")
    return track, placed, tts_calls


def _is_missing_audio_error(exc: subprocess.CalledProcessError) -> bool:
    stderr = exc.stderr
    msg = stderr.decode("utf-8", errors="replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
    low = msg.lower()
    return "does not contain any stream" in low or "matches no streams" in low or "no audio" in low


def decode_audio(path: Path | str, seek_s: float, duration_s: float, loop: bool = False) -> np.ndarray:
    """Decode audio stream to mono float32 at SR, padding or trimming to exact target length."""
    target_len = max(0, int(duration_s * SR))
    if target_len == 0:
        return np.zeros(0, dtype=np.float32)
    cmd = ["ffmpeg", "-v", "error"]
    if loop:
        cmd.extend(["-stream_loop", "-1"])
    cmd.extend([
        "-ss", f"{max(0.0, float(seek_s)):.6f}",
        "-i", str(path),
        "-t", f"{float(duration_s):.6f}",
        "-ac", "1", "-ar", str(SR), "-f", "f32le", "-",
    ])
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=120, check=True)
    except subprocess.CalledProcessError as exc:
        if _is_missing_audio_error(exc):
            return np.zeros(target_len, dtype=np.float32)
        raise
    n_bytes = (len(res.stdout) // 4) * 4
    pcm = np.frombuffer(res.stdout[:n_bytes], dtype=np.float32).copy()
    if len(pcm) < target_len:
        out = np.zeros(target_len, dtype=np.float32)
        out[: len(pcm)] = pcm
        return out
    return pcm[:target_len].copy()


def speech_windows(segments: list[Segment]) -> list[tuple[float, float]]:
    """Return (start, end) speech intervals in seconds."""
    return [(float(seg.start), float(seg.end)) for seg in segments]


def duck_envelope(n: int, windows: list[tuple[float, float]] | tuple[tuple[float, float], ...], base_gain: float) -> np.ndarray:
    """Compute per-sample gain envelope with linear ramps around speech windows."""
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    env = np.full(n, float(base_gain), dtype=np.float32)
    if not windows or base_gain == 0.0:
        return env
    for start, end in windows:
        if end <= start:
            continue
        lo = max(0, int(math.floor((start - DUCK_DOWN_S) * SR)))
        hi = min(n, int(math.ceil((end + DUCK_UP_S) * SR)) + 1)
        if lo >= hi:
            continue
        t = np.arange(lo, hi, dtype=np.float64) / SR
        down = np.clip((t - (start - DUCK_DOWN_S)) / DUCK_DOWN_S, 0.0, 1.0) if DUCK_DOWN_S > 0 else np.where(t >= start, 1.0, 0.0)
        up = np.clip((end + DUCK_UP_S - t) / DUCK_UP_S, 0.0, 1.0) if DUCK_UP_S > 0 else np.where(t <= end, 1.0, 0.0)
        win_gain = float(base_gain) * (1.0 - (1.0 - DUCK_GAIN) * np.minimum(down, up))
        env[lo:hi] = np.minimum(env[lo:hi], win_gain.astype(np.float32))
    return env


def mix(
    clip_len: float,
    *,
    voice: np.ndarray | None = None,
    original: np.ndarray | None = None,
    original_gain: float = 1.0,
    music: np.ndarray | None = None,
    music_gain: float = 0.0,
    windows: list[tuple[float, float]] | tuple[tuple[float, float], ...] = (),
) -> np.ndarray:
    """Sum voice, scaled original, and ducked music into a new peak-limited float32 array."""
    n = max(0, int(clip_len * SR))
    out = np.zeros(n, dtype=np.float32)
    if n == 0:
        return out
    if voice is not None:
        k = min(n, len(voice))
        out[:k] += np.asarray(voice[:k], dtype=np.float32)
    if original is not None and original_gain != 0.0:
        k = min(n, len(original))
        out[:k] += np.asarray(original[:k], dtype=np.float32) * np.float32(original_gain)
    if music is not None and music_gain != 0.0:
        k = min(n, len(music))
        env = duck_envelope(n, windows, float(music_gain))
        out[:k] += np.asarray(music[:k], dtype=np.float32) * env[:k]
    peak = float(np.max(np.abs(out)))
    if peak > 0.98:
        target = float(np.nextafter(np.float32(0.98), np.float32(0)))
        out = (out * np.float32(target / peak)).astype(np.float32, copy=False)
        if float(np.max(np.abs(out))) > 0.98:
            out = np.clip(out, -target, target)
    return out


def write_wav(path: Path | str, pcm: np.ndarray) -> None:
    """Write a mono float32 PCM array as stereo 16-bit 48 kHz WAV."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mono = np.clip(np.asarray(pcm, dtype=np.float32), -1.0, 1.0)
    i16 = np.clip(np.round(mono * 32767.0), -32768, 32767).astype(np.int16)
    stereo = np.column_stack((i16, i16)).astype(np.int16, copy=False)
    with wave.open(str(out_path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(stereo.tobytes())


def caption_words_from_segments(placed: list[Segment], clip_start: float) -> list[Word]:
    """Distribute each placed segment's timing across its words in the source timeline."""
    words: list[Word] = []
    for seg in placed:
        tokens = seg.text.split()
        if not tokens:
            continue
        dur = max(0.0, seg.end - seg.start)
        weights = [len(tok) + 1 for tok in tokens]
        total_w = sum(weights)
        t = seg.start
        last_idx = len(tokens) - 1
        for idx, (tok, weight) in enumerate(zip(tokens, weights)):
            t_next = seg.start + dur if idx == last_idx else t + dur * (weight / total_w)
            words.append(Word(start=clip_start + t, end=clip_start + t_next, text=tok))
            t = t_next
    return words


def _cfg_get(obj, key: str, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _unpack_enhance(enhance, music_path: Path | None) -> tuple[bool, str, str, str, bool, float]:
    vo = _cfg_get(enhance, "voiceover")
    music = _cfg_get(enhance, "music")
    vo_on = bool(_cfg_get(vo, "enabled", False))
    language = _cfg_get(vo, "language", "source") or "source"
    voice = _cfg_get(vo, "voice", "auto") or "auto"
    original_audio = _cfg_get(vo, "original_audio", "mute") or "mute"
    music_mode = _cfg_get(music, "mode", "off") or "off"
    music_on = music_mode != "off" and music_path is not None
    music_gain = float(_cfg_get(music, "volume", 0) or 0) / 100.0 if music_on else 0.0
    return vo_on, language, voice, original_audio, music_on, music_gain


def _prepare_voiceover(
    db, *, fanpage, words, clip_start: float, clip_end: float,
    language: str, voice: str, original_audio: str, workdir: Path, provider,
) -> tuple[np.ndarray, list[Segment], int, float]:
    segs = segments_from_words(words, clip_start, clip_end)
    if not segs:
        raise VoiceoverError("no transcript words in clip")
    try:
        resolved_voice = resolve_voice(voice)
        active_provider = provider if provider is not None else get_provider()
    except ValueError as exc:
        raise VoiceoverError(str(exc)) from exc
    translated = translate_segments(db, segs, language, fanpage)
    voice_pcm, placed, tts_calls = build_voice_track(
        translated, resolved_voice, language, clip_end - clip_start, workdir, active_provider,
    )
    orig_gain = 0.0 if original_audio == "mute" else ORIGINAL_LOW_GAIN
    return voice_pcm, placed, tts_calls, orig_gain


def _decode_music_optional(music_path: Path | None, clip_len: float, music_on: bool) -> tuple[np.ndarray | None, bool]:
    if not music_on or music_path is None:
        return None, False
    try:
        return decode_audio(music_path, 0.0, clip_len, loop=True), True
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        logger.warning("yt_clip_audio: failed to decode music %s, continuing without music: %s", music_path, exc)
        return None, False


def build_clip_audio(
    db, *, fanpage, enhance, words, clip_start: float, clip_end: float,
    source_path: Path, source_seek_s: float, music_path: Path | None, workdir: Path, provider=None,
) -> ClipAudio | None:
    """Build mixed clip audio WAV and optional translated caption words, or None if disabled."""
    vo_on, language, voice, original_audio, music_on, music_gain = _unpack_enhance(enhance, music_path)
    if not vo_on and not music_on:
        return None
    clip_len = clip_end - clip_start
    if vo_on:
        voice_pcm, placed, tts_calls, orig_gain = _prepare_voiceover(
            db, fanpage=fanpage, words=words, clip_start=clip_start, clip_end=clip_end,
            language=language, voice=voice, original_audio=original_audio, workdir=workdir, provider=provider,
        )
        windows = speech_windows(placed)
        seg_count = len(placed)
        caption_words = caption_words_from_segments(placed, clip_start) if language != "source" else None
    else:
        orig_segs = segments_from_words(words, clip_start, clip_end)
        voice_pcm, tts_calls, orig_gain = None, 0, 1.0
        windows = speech_windows(orig_segs)
        seg_count = len(orig_segs)
        caption_words = None
    n_samples = max(0, int(clip_len * SR))
    original_pcm = (
        np.zeros(n_samples, dtype=np.float32)
        if orig_gain == 0.0
        else decode_audio(source_path, source_seek_s, clip_len)
    )
    music_pcm, music_on = _decode_music_optional(music_path, clip_len, music_on)
    pcm = mix(
        clip_len, voice=voice_pcm, original=original_pcm, original_gain=orig_gain,
        music=music_pcm, music_gain=music_gain if music_on else 0.0, windows=windows,
    )
    wav_path = Path(workdir) / "clip_audio.wav"
    write_wav(wav_path, pcm)
    logger.info(
        "yt_clip_audio: segments=%d tts_calls=%d language=%s music=%s",
        seg_count, tts_calls, language if vo_on else "off", "on" if music_on else "off",
    )
    return ClipAudio(wav_path=wav_path, caption_words=caption_words, tts_calls=tts_calls)
