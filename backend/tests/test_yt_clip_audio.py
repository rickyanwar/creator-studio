import io
import json
import math
import struct
import subprocess
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from app.services import gptcli_client, news_copywriter
from app.services.prompt_polish import PolishUnavailable
from app.services.yt_clip_audio import (
    DUCK_DOWN_S,
    DUCK_GAIN,
    DUCK_UP_S,
    EARLY_START_S,
    MAX_CHUNK_S,
    MAX_CHUNKS,
    MAX_TEMPO,
    MAX_WORDS_PER_S,
    MIN_CHUNK_S,
    ORIGINAL_LOW_GAIN,
    SR,
    TARGET_CHUNK_S,
    TRANSLATE_THREAD,
    TTS_STYLE,
    ClipAudio,
    Segment,
    VoiceoverError,
    build_clip_audio,
    build_voice_track,
    caption_words_from_segments,
    decode_audio,
    duck_envelope,
    mix,
    segments_from_words,
    speech_windows,
    translate_segments,
    write_wav,
)
from app.services.yt_transcript import Word


def _sine_wav_bytes(duration_s: float, *, rate: int = 24000, freq: float = 440.0, amp: int = 8000) -> bytes:
    n = round(duration_s * rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        frames = b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / rate))) for i in range(n))
        w.writeframes(frames)
    return buf.getvalue()


def _write_sine_wav(path, duration_s: float, *, rate: int = 48000, freq: float = 440.0, amp: int = 8000):
    path.write_bytes(_sine_wav_bytes(duration_s, rate=rate, freq=freq, amp=amp))
    return path


def _make_enhance(*, vo_enabled=False, language="source", voice="auto", original_audio="mute", music_mode="off", volume=20):
    return SimpleNamespace(
        voiceover=SimpleNamespace(
            enabled=vo_enabled,
            language=language,
            voice=voice,
            original_audio=original_audio,
        ),
        music=SimpleNamespace(mode=music_mode, volume=volume),
    )


def test_segments_from_words_empty():
    assert segments_from_words([], 0.0, 10.0) == []
    words = [Word(0.0, 0.5, "before"), Word(10.0, 10.5, "at_end"), Word(11.0, 11.5, "after")]
    assert segments_from_words(words, 1.0, 10.0) == []


def test_segments_from_words_splits_at_pauses_and_max_chunk():
    words = [
        # Short pause (< 7.5s) is NOT split even with gap >= PAUSE_S
        Word(10.0, 10.4, "Intro"),
        Word(11.0, 19.0, "body_a"),
        # Now cur_dur = 9.0 >= TARGET_CHUNK_S * 0.5 (7.5) and gap = 0.5 >= PAUSE_S -> split
        Word(19.5, 29.0, "part_b"),
        # Internal >= 0.2s gap inside last 40% of chunk when adding next word exceeds MAX_CHUNK_S (25s)
        Word(29.05, 36.0, "part_c"),
        Word(36.3, 44.0, "tail_a"),
        Word(44.05, 45.2, "overflow"),
    ]
    segs = segments_from_words(words, 10.0, 50.0)
    assert segs == [
        Segment(start=0.0, end=pytest.approx(9.0), text="Intro body_a"),
        Segment(start=pytest.approx(9.5), end=pytest.approx(26.0), text="part_b part_c"),
        Segment(start=pytest.approx(26.3), end=pytest.approx(35.2), text="tail_a overflow"),
    ]


def test_segments_from_words_294_words_109s_balanced_chunks():
    words = []
    t = 0.0
    for i in range(294):
        words.append(Word(t, t + 0.30, f"w{i}"))
        gap = 0.25 if (i + 1) % 25 == 0 else 0.06
        t += 0.30 + gap
    segs = segments_from_words(words, 0.0, 183.8)
    assert len(segs) > 1
    assert all((s.end - s.start) <= MAX_CHUNK_S for s in segs)
    assert all((s.end - s.start) >= MIN_CHUNK_S for s in segs)
    assert " ".join(s.text for s in segs).split() == [f"w{i}" for i in range(294)]

    # Single short-speech clip stays as one chunk even though < MIN_CHUNK_S
    short_segs = segments_from_words([Word(1.0, 1.8, "Short"), Word(1.9, 2.2, "clip")], 0.0, 5.0)
    assert short_segs == [Segment(start=pytest.approx(1.0), end=pytest.approx(2.2), text="Short clip")]


def test_segments_from_words_merges_short_trailing_and_prefers_smaller_gap():
    # 10s main chunk + 0.6s pause + 1-word 0.8s trailing segment -> merged into neighbour
    words = [
        Word(0.0, 10.0, "main"),
        Word(10.6, 11.4, "last"),
    ]
    segs = segments_from_words(words, 0.0, 15.0)
    assert segs == [Segment(start=0.0, end=pytest.approx(11.4), text="main last")]

    # Short middle segment (< 3s) merges into the neighbour with the smaller gap
    words_mid = [
        Word(0.0, 9.0, "left"),
        Word(10.0, 11.0, "short"),   # left gap = 1.0
        Word(11.5, 20.0, "right"),   # right gap = 0.5 -> merge right
    ]
    segs_mid = segments_from_words(words_mid, 0.0, 25.0)
    assert segs_mid == [
        Segment(start=0.0, end=pytest.approx(9.0), text="left"),
        Segment(start=pytest.approx(10.0), end=pytest.approx(20.0), text="short right"),
    ]


def test_segments_from_words_exceeding_max_chunks_raises():
    words = []
    t = 0.0
    for i in range(MAX_CHUNKS + 1):
        words.append(Word(t, t + 8.0, f"chunk{i}"))
        t += 8.6
    with pytest.raises(VoiceoverError, match="clip too long for voice-over"):
        segments_from_words(words, 0.0, t + 1.0)


def test_segments_from_words_drops_noise_tokens():
    words = [
        Word(1.0, 1.5, "[Music]"),
        Word(1.6, 2.0, "Hello"),
        Word(2.1, 2.4, "[ __ ]"),
        Word(2.5, 2.9, "world"),
        Word(3.0, 3.5, " [Music] "),
    ]
    segs = segments_from_words(words, 0.0, 5.0)
    assert segs == [
        Segment(start=pytest.approx(1.6), end=pytest.approx(2.9), text="Hello world"),
    ]
    assert segments_from_words([Word(0.2, 0.8, "[Music]"), Word(1.0, 1.4, "[ __ ]")], 0.0, 5.0) == []


def test_segments_from_words_continuous_speech_025s_gaps_targets_15_to_25s():
    words = []
    t = 0.0
    # 40 blocks of 8 words (~3.16 s each) with a 0.25 s gap after each block (~126 s total)
    for block in range(40):
        for j in range(8):
            w_start = t
            w_end = w_start + 0.32
            words.append(Word(w_start, w_end, f"w{block}_{j}"))
            gap = 0.25 if j == 7 else 0.05
            t = w_end + gap
    segs = segments_from_words(words, 0.0, t + 1.0)
    assert len(segs) == 8
    assert all(TARGET_CHUNK_S <= (s.end - s.start) <= MAX_CHUNK_S for s in segs)


def test_translation_prompt_uses_json_id_array():
    from app.services.yt_clip_audio import _translation_prompt

    prompt = _translation_prompt([Segment(0.0, 2.0, "Café & José"), Segment(2.1, 4.0, "Second")], "Indonesian")
    assert '[{"id": 1, "text": "Café & José"}, {"id": 2, "text": "Second"}]' in prompt
    assert '"segments"' in prompt
    assert "never merging or splitting" in prompt


def test_parse_translation_good_and_failures():
    from app.services.yt_clip_audio import _parse_translation

    # Old string-list shape still accepted
    raw = 'Sure!\n```json\n{"segments": ["Halo dunia", "Apa kabar"]}\n```'
    assert _parse_translation(raw, 2) == ["Halo dunia", "Apa kabar"]

    # New id-shaped answer out of order -> ordered texts
    out_of_order = json.dumps({
        "segments": [
            {"id": 3, "text": "Ketiga"},
            {"id": 1, "text": "Pertama"},
            {"id": 2, "text": "Kedua"},
        ]
    })
    assert _parse_translation(out_of_order, 3) == ["Pertama", "Kedua", "Ketiga"]

    # Missing id (e.g. 1, 2, 4 for n=3) -> ValueError
    with pytest.raises(ValueError):
        _parse_translation(json.dumps({"segments": [{"id": 1, "text": "a"}, {"id": 2, "text": "b"}, {"id": 4, "text": "c"}]}), 3)

    # Duplicate id (e.g. 1, 1, 2 for n=3) -> ValueError
    with pytest.raises(ValueError):
        _parse_translation(json.dumps({"segments": [{"id": 1, "text": "a"}, {"id": 1, "text": "b"}, {"id": 2, "text": "c"}]}), 3)

    # Merged (6 of 8) -> ValueError
    merged_6_of_8 = json.dumps({"segments": [{"id": i, "text": f"seg {i}"} for i in range(1, 7)]})
    with pytest.raises(ValueError, match="expected 8 translated segments, got 6"):
        _parse_translation(merged_6_of_8, 8)

    # Bool id or empty text -> ValueError
    with pytest.raises(ValueError):
        _parse_translation(json.dumps({"segments": [{"id": True, "text": "a"}]}), 1)

    with pytest.raises(ValueError):
        _parse_translation(json.dumps({"segments": [{"id": 1, "text": "   "}]}), 1)

    with pytest.raises(ValueError):
        _parse_translation('{"segments": ["only one"]}', 2)

    with pytest.raises(ValueError):
        _parse_translation('{"segments": ["ok", "   "]}', 2)

    with pytest.raises(ValueError):
        _parse_translation("not json at all", 1)


def test_translate_segments_source_passthrough(monkeypatch):
    segs = [Segment(0.5, 1.5, "Hello"), Segment(2.0, 3.0, "World")]
    called = []
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: called.append("endpoint"))
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", lambda *a, **kw: called.append("router"))

    out = translate_segments(None, segs, "source", SimpleNamespace(id=1))
    assert out == segs
    assert called == []


def test_translate_segments_free_ok(monkeypatch):
    segs = [Segment(0.5, 1.5, "Hello Max"), Segment(2.0, 3.0, "Great lap")]
    endpoint = SimpleNamespace(base_url="http://free.invalid", token="tok", profile="kedua")
    gen_calls = []

    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: endpoint)

    def fake_generate_text(ep, prompt, *, news_thread=None, max_wait_s=None):
        gen_calls.append((ep, prompt, news_thread, max_wait_s))
        return SimpleNamespace(text='{"segments": ["Halo Max", "Putaran hebat"]}')

    monkeypatch.setattr(gptcli_client, "generate_text", fake_generate_text)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", lambda *a, **kw: pytest.fail("should not fall back"))

    out = translate_segments(SimpleNamespace(), segs, "Indonesian", SimpleNamespace(id=7))
    assert out == [
        Segment(0.5, 1.5, "Halo Max"),
        Segment(2.0, 3.0, "Putaran hebat"),
    ]
    assert len(gen_calls) == 1
    assert gen_calls[0][0] is endpoint
    assert gen_calls[0][2] == TRANSLATE_THREAD
    assert gen_calls[0][3] == 240
    assert "Indonesian" in gen_calls[0][1]
    assert "Use natural spoken phrasing suitable for dubbing" in gen_calls[0][1]


def test_translate_segments_free_fails_falls_back_to_router(monkeypatch):
    segs = [Segment(1.0, 2.5, "Box now")]
    endpoint = SimpleNamespace(base_url="http://free.invalid", token="tok", profile="kedua")
    router_calls = []

    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: endpoint)
    monkeypatch.setattr(
        gptcli_client,
        "generate_text",
        lambda *a, **kw: (_ for _ in ()).throw(PolishUnavailable("chatgpt_busy", "busy")),
    )

    def fake_fallback(prompt, parse_fn, force_provider=None, *, context, fanpage_id=None):
        router_calls.append((context, fanpage_id, force_provider))
        return parse_fn(json.dumps({"segments": ["Masuk pit sekarang"]})), "router"

    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", fake_fallback)

    out = translate_segments(SimpleNamespace(), segs, "Indonesian", SimpleNamespace(id=42))
    assert out == [Segment(1.0, 2.5, "Masuk pit sekarang")]
    assert router_calls == [("yt_clip_translate", 42, None)]


def test_translate_segments_both_fail_raises(monkeypatch):
    segs = [Segment(0.0, 1.0, "Hello")]
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)
    monkeypatch.setattr(
        news_copywriter,
        "_generate_with_fallback",
        lambda *a, **kw: (_ for _ in ()).throw(ValueError("bad output")),
    )

    with pytest.raises(VoiceoverError, match="translation failed"):
        translate_segments(None, segs, "Spanish", SimpleNamespace(id=9))


def test_build_voice_track_placement_tempo_and_immutability(tmp_path):
    two_sec_wav = _sine_wav_bytes(2.0, rate=24000)
    calls = []

    class FakeProvider:
        name = "fake"

        def synthesize(self, text, voice, style, language):
            calls.append((text, voice, style, language))
            return two_sec_wav, "fake-model"

    # First segment starts at 1.0s -> early start places it at 1.0 - 0.8 = 0.2s.
    # Slot ends at seg1.start = 1.8s -> avail = 1.6s -> tempo = 2.0/1.6 = 1.25 <= MAX_TEMPO (1.3).
    # Second segment has seg1.start = 1.8s, but cursor = ~1.8 + 0.12 = ~1.92 -> pushed to cursor.
    segs = [Segment(1.0, 1.7, "Short slot"), Segment(1.8, 3.5, "Second line.")]
    segs_snapshot = list(segs)

    track, placed, tts_calls = build_voice_track(segs, "Iapetus", "source", 5.0, tmp_path, FakeProvider())

    assert segs == segs_snapshot
    assert tts_calls == 2
    assert track.dtype == np.float32
    assert len(track) == int(5.0 * SR)
    assert calls == [
        ("Short slot.", "Iapetus", TTS_STYLE, "the same language as the text"),
        ("Second line.", "Iapetus", TTS_STYLE, "the same language as the text"),
    ]
    assert placed[0].start == pytest.approx(1.0 - EARLY_START_S)
    assert placed[0].end - placed[0].start == pytest.approx(1.6, abs=0.05)
    assert placed[1].start == pytest.approx(placed[0].end + 0.12, abs=1e-4)
    assert placed[1].end - placed[1].start == pytest.approx(2.0, abs=0.05)
    assert np.max(np.abs(track[int(placed[0].start * SR) : int(placed[0].end * SR)])) > 0.05


def test_build_voice_track_truncation_guard_retries_once_and_fails_or_passes(tmp_path):
    short_wav = _sine_wav_bytes(1.0, rate=24000)
    ok_wav = _sine_wav_bytes(6.0, rate=24000)
    twenty_words = " ".join(f"w{i}" for i in range(20))
    assert 20 / 1.0 > MAX_WORDS_PER_S

    class AlwaysTruncatedProvider:
        name = "trunc"

        def __init__(self):
            self.calls = 0

        def synthesize(self, text, voice, style, language):
            self.calls += 1
            return short_wav, "fake-model"

    p_fail = AlwaysTruncatedProvider()
    with pytest.raises(VoiceoverError, match="tts output truncated"):
        build_voice_track([Segment(0.0, 7.0, twenty_words)], "Iapetus", "English", 8.0, tmp_path / "fail", p_fail)
    assert p_fail.calls == 2

    class RetryOkProvider:
        name = "retry-ok"

        def __init__(self):
            self.calls = 0

        def synthesize(self, text, voice, style, language):
            self.calls += 1
            return (short_wav if self.calls == 1 else ok_wav), "fake-model"

    p_ok = RetryOkProvider()
    _, placed, tts_calls = build_voice_track(
        [Segment(0.0, 7.0, twenty_words)], "Iapetus", "English", 8.0, tmp_path / "ok", p_ok,
    )
    assert p_ok.calls == 2
    assert tts_calls == 2
    assert placed[0].end - placed[0].start == pytest.approx(6.0, abs=0.05)


def test_build_voice_track_early_start_clamps_to_zero_and_respects_cursor(tmp_path):
    one_sec_wav = _sine_wav_bytes(1.0, rate=24000)

    class FixedProvider:
        name = "fixed"

        def synthesize(self, text, voice, style, language):
            return one_sec_wav, "fake-model"

    segs = [
        Segment(0.3, 1.3, "First line"),
        Segment(3.0, 4.0, "Second line"),
        Segment(3.2, 4.2, "Third line"),
    ]
    _, placed, _ = build_voice_track(segs, "Iapetus", "English", 6.0, tmp_path, FixedProvider())
    assert placed[0].start == pytest.approx(0.0)
    assert placed[1].start == pytest.approx(3.0 - EARLY_START_S)
    assert placed[2].start == pytest.approx(placed[1].end + 0.12, abs=1e-4)


def test_build_voice_track_reference_fixture_eight_12s_chunks_fit(tmp_path):
    ratios = [1.06, 1.12, 1.18, 1.24, 1.30, 1.15, 1.22, 1.28]
    assert all(1.06 <= r <= MAX_TEMPO for r in ratios)
    wavs = [_sine_wav_bytes(12.0 * r, rate=24000) for r in ratios]

    class RatioProvider:
        name = "ratio"

        def __init__(self):
            self.idx = 0

        def synthesize(self, text, voice, style, language):
            wav = wavs[self.idx]
            self.idx += 1
            return wav, "fake-model"

    chunk_text = " ".join(["kata"] * 20)
    segs = [Segment(i * 12.0, (i + 1) * 12.0, chunk_text) for i in range(8)]
    clip_len = 8 * 12.0

    track, placed, tts_calls = build_voice_track(segs, "Iapetus", "Indonesian", clip_len, tmp_path, RatioProvider())
    assert tts_calls == 8
    assert len(placed) == 8
    assert len(track) == int(clip_len * SR)
    assert placed[-1].end <= clip_len + 0.3


def test_build_voice_track_errors(tmp_path):
    class BoomProvider:
        name = "boom"

        def synthesize(self, text, voice, style, language):
            raise RuntimeError("API 500")

    with pytest.raises(VoiceoverError, match="no transcript words in clip"):
        build_voice_track([], "Iapetus", "English", 2.0, tmp_path, BoomProvider())

    with pytest.raises(VoiceoverError, match="tts failed: API 500"):
        build_voice_track([Segment(0.0, 1.0, "Hi")], "Iapetus", "English", 2.0, tmp_path, BoomProvider())


def test_build_voice_track_overflow_raises_voiceover_error(tmp_path):
    long_wav = _sine_wav_bytes(3.0, rate=24000)

    class LongProvider:
        name = "long"

        def synthesize(self, text, voice, style, language):
            return long_wav, "fake-model"

    # 3.0s audio sped up by MAX_TEMPO (1.3) -> ~2.3s, placed at 0.0 -> ends > 1.5 + 0.3
    with pytest.raises(VoiceoverError, match="voice-over does not fit the clip"):
        build_voice_track([Segment(0.0, 1.0, "Too long for clip")], "Iapetus", "English", 1.5, tmp_path, LongProvider())


def test_duck_envelope_and_mix_and_immutability():
    n = int(3.0 * SR)
    windows = speech_windows([Segment(1.0, 1.5, "a"), Segment(1.7, 2.0, "b")])
    env = duck_envelope(n, windows, 0.4)

    # Outside any window/ramp
    assert env[0] == pytest.approx(0.4)
    assert env[int((1.0 - DUCK_DOWN_S) * SR)] == pytest.approx(0.4)
    assert env[int((2.0 + DUCK_UP_S) * SR)] == pytest.approx(0.4)
    # Midpoint of ramp down into first window
    mid_down = int((1.0 - DUCK_DOWN_S / 2) * SR)
    assert env[mid_down] == pytest.approx(0.4 * (1.0 + DUCK_GAIN) / 2, abs=1e-3)
    # Inside speech window
    assert env[int(1.25 * SR)] == pytest.approx(0.4 * DUCK_GAIN)
    # Overlapping release/attack region (between 1.5 and 1.7, gap 0.2 < DUCK_UP_S+DUCK_DOWN_S=0.6) takes minimum gain
    mid_gap = int(1.6 * SR)
    assert env[mid_gap] < 0.4

    voice = np.full(n, 0.9, dtype=np.float32)
    original = np.full(n, 0.6, dtype=np.float32)
    music = np.full(n, 0.5, dtype=np.float32)
    voice_copy, orig_copy, music_copy = voice.copy(), original.copy(), music.copy()

    mixed = mix(3.0, voice=voice, original=original, original_gain=0.5, music=music, music_gain=0.4, windows=windows)
    assert mixed.dtype == np.float32
    assert len(mixed) == n
    assert float(np.max(np.abs(mixed))) <= 0.98
    assert float(np.max(np.abs(mixed))) == pytest.approx(0.98, abs=1e-4)
    assert np.array_equal(voice, voice_copy)
    assert np.array_equal(original, orig_copy)
    assert np.array_equal(music, music_copy)


def test_decode_audio_pads_loops_and_missing_audio_stream(tmp_path):
    short_wav = _write_sine_wav(tmp_path / "short.wav", 0.3)

    padded = decode_audio(short_wav, 0.0, 1.0, loop=False)
    assert len(padded) == SR
    assert padded.dtype == np.float32
    assert np.max(np.abs(padded[: int(0.25 * SR)])) > 0.05
    assert np.max(np.abs(padded[int(0.4 * SR) :])) == 0.0

    looped = decode_audio(short_wav, 0.0, 1.0, loop=True)
    assert len(looped) == SR
    assert np.max(np.abs(looped[int(0.5 * SR) : int(0.8 * SR)])) > 0.05

    no_audio = tmp_path / "no_audio.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.5", "-t", "0.5", str(no_audio)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    zeros = decode_audio(no_audio, 0.0, 0.5)
    assert len(zeros) == int(0.5 * SR)
    assert np.all(zeros == 0.0)


def test_caption_words_from_segments_monotonic_and_offset():
    placed = [
        Segment(0.5, 2.0, "Hello everyone"),
        Segment(2.3, 3.3, "Fast"),
    ]
    words = caption_words_from_segments(placed, 100.0)
    assert [w.text for w in words] == ["Hello", "everyone", "Fast"]
    assert words[0].start == pytest.approx(100.5)
    assert words[1].end == pytest.approx(102.0)
    assert words[2].start == pytest.approx(102.3)
    assert words[2].end == pytest.approx(103.3)
    # Longer word gets proportionally larger slice: len("everyone")+1 = 9 vs len("Hello")+1 = 6
    dur0 = words[0].end - words[0].start
    dur1 = words[1].end - words[1].start
    assert dur1 > dur0
    for a, b in zip(words, words[1:]):
        assert a.start < a.end <= b.start


def test_build_clip_audio_neither_enabled_returns_none(tmp_path):
    out = build_clip_audio(
        None,
        fanpage=SimpleNamespace(id=1),
        enhance=_make_enhance(vo_enabled=False, music_mode="off"),
        words=[],
        clip_start=0.0,
        clip_end=2.0,
        source_path=tmp_path / "src.wav",
        source_seek_s=0.0,
        music_path=None,
        workdir=tmp_path,
    )
    assert out is None


def test_build_clip_audio_music_only(tmp_path):
    src = _write_sine_wav(tmp_path / "src.wav", 2.0, freq=220.0, amp=4000)
    mus = _write_sine_wav(tmp_path / "music.wav", 0.5, freq=660.0, amp=4000)
    words = [Word(10.2, 11.2, "Talking")]

    res = build_clip_audio(
        None,
        fanpage=SimpleNamespace(id=1),
        enhance=_make_enhance(vo_enabled=False, music_mode="random", volume=30),
        words=words,
        clip_start=10.0,
        clip_end=12.0,
        source_path=src,
        source_seek_s=0.0,
        music_path=mus,
        workdir=tmp_path / "work",
    )

    assert isinstance(res, ClipAudio)
    assert res.wav_path.exists()
    assert res.caption_words is None
    assert res.tts_calls == 0
    with wave.open(str(res.wav_path), "rb") as w:
        assert w.getnchannels() == 2
        assert w.getsampwidth() == 2
        assert w.getframerate() == SR
        assert w.getnframes() == 2 * SR


def test_build_clip_audio_vo_with_translation(monkeypatch, tmp_path):
    src = _write_sine_wav(tmp_path / "src.wav", 2.5, freq=220.0, amp=4000)
    mus = _write_sine_wav(tmp_path / "music.wav", 0.6, freq=660.0, amp=4000)
    words = [Word(50.2, 50.6, "Max"), Word(50.65, 51.0, "wins"), Word(51.6, 52.1, "today")]
    synth_wav = _sine_wav_bytes(1.2, rate=24000)
    tts_seen = []

    class FakeProvider:
        name = "fake"

        def synthesize(self, text, voice, style, language):
            tts_seen.append((text, voice, language))
            return synth_wav, "fake-m"

    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)
    monkeypatch.setattr(
        news_copywriter, "_generate_with_fallback",
        lambda prompt, parse_fn, *a, **kw: (parse_fn('{"segments": ["Max menang hari ini"]}'), "router"),
    )
    enhance = _make_enhance(vo_enabled=True, language="Indonesian", voice="auto", original_audio="low", music_mode="track", volume=20)
    res = build_clip_audio(
        None, fanpage=SimpleNamespace(id=3), enhance=enhance, words=words,
        clip_start=50.0, clip_end=52.5, source_path=src, source_seek_s=0.0,
        music_path=mus, workdir=tmp_path / "work_vo", provider=FakeProvider(),
    )
    assert res is not None and res.wav_path.exists()
    assert res.tts_calls == 1
    assert tts_seen == [("Max menang hari ini.", "Iapetus", "Indonesian")]
    assert res.caption_words is not None
    assert [w.text for w in res.caption_words] == ["Max", "menang", "hari", "ini"]
    assert res.caption_words[0].start >= 50.0 and res.caption_words[-1].end <= 52.5
    assert ORIGINAL_LOW_GAIN == 0.15


def test_write_wav_duplicates_mono_to_stereo(tmp_path):
    pcm = np.array([0.0, 0.5, -0.5, 1.5], dtype=np.float32)
    out = tmp_path / "stereo.wav"
    write_wav(out, pcm)
    with wave.open(str(out), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (2, 2, SR, 4)
        frames = np.frombuffer(w.readframes(4), dtype=np.int16).reshape(-1, 2)
    assert np.array_equal(frames[:, 0], frames[:, 1])
    assert frames[3, 0] == 32767


def test_build_clip_audio_vo_source_language_dict_and_no_words(tmp_path):
    src = _write_sine_wav(tmp_path / "src.wav", 1.5, freq=220.0, amp=4000)
    synth_wav = _sine_wav_bytes(0.4, rate=24000)

    class FakeProvider:
        name = "fake"

        def synthesize(self, text, voice, style, language):
            assert voice == "Charon"
            assert language == "the same language as the text"
            return synth_wav, "fake-m"

    enhance_dict = {
        "voiceover": {"enabled": True, "language": "source", "voice": "Charon", "original_audio": "mute"},
        "music": {"mode": "off", "volume": 12},
    }
    res = build_clip_audio(
        None,
        fanpage=SimpleNamespace(id=1),
        enhance=enhance_dict,
        words=[Word(0.1, 0.5, "One")],
        clip_start=0.0,
        clip_end=1.5,
        source_path=src,
        source_seek_s=0.0,
        music_path=None,
        workdir=tmp_path / "src_lang",
        provider=FakeProvider(),
    )
    assert res is not None
    assert res.caption_words is None
    assert res.tts_calls == 1
    assert res.wav_path.exists()

    with pytest.raises(VoiceoverError, match="no transcript words in clip"):
        build_clip_audio(
            None,
            fanpage=SimpleNamespace(id=1),
            enhance=enhance_dict,
            words=[],
            clip_start=0.0,
            clip_end=1.5,
            source_path=src,
            source_seek_s=0.0,
            music_path=None,
            workdir=tmp_path / "empty_words",
            provider=FakeProvider(),
        )


def test_build_clip_audio_mute_skips_source_decode(monkeypatch, tmp_path):
    src = tmp_path / "missing_src.mp4"
    mus = _write_sine_wav(tmp_path / "music.wav", 0.5, freq=500.0, amp=4000)
    synth_wav = _sine_wav_bytes(0.4, rate=24000)
    decode_calls = []

    from app.services import yt_clip_audio

    real_decode = yt_clip_audio.decode_audio

    def spy_decode(path, seek_s, duration_s, loop=False):
        decode_calls.append(path)
        return real_decode(path, seek_s, duration_s, loop=loop)

    monkeypatch.setattr(yt_clip_audio, "decode_audio", spy_decode)

    class FakeProvider:
        name = "fake"

        def synthesize(self, text, voice, style, language):
            return synth_wav, "fake-m"

    enhance = _make_enhance(vo_enabled=True, language="source", voice="Iapetus", original_audio="mute", music_mode="track", volume=15)
    res = build_clip_audio(
        None,
        fanpage=SimpleNamespace(id=1),
        enhance=enhance,
        words=[Word(0.1, 0.5, "One")],
        clip_start=0.0,
        clip_end=1.5,
        source_path=src,
        source_seek_s=0.0,
        music_path=mus,
        workdir=tmp_path / "mute_skip",
        provider=FakeProvider(),
    )
    assert res is not None and res.wav_path.exists()
    assert decode_calls == [mus]


def test_build_clip_audio_corrupt_music_logs_warning_and_continues(monkeypatch, tmp_path, caplog):
    src = _write_sine_wav(tmp_path / "src.wav", 1.5, freq=220.0, amp=4000)
    corrupt_mus = tmp_path / "corrupt.mp3"
    corrupt_mus.write_bytes(b"not-real-audio")

    from app.services import yt_clip_audio

    real_decode = yt_clip_audio.decode_audio

    def fail_music_decode(path, seek_s, duration_s, loop=False):
        if path == corrupt_mus:
            raise subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"Invalid data")
        return real_decode(path, seek_s, duration_s, loop=loop)

    monkeypatch.setattr(yt_clip_audio, "decode_audio", fail_music_decode)

    with caplog.at_level("WARNING", logger="app.services.yt_clip_audio"):
        res = build_clip_audio(
            None,
            fanpage=SimpleNamespace(id=1),
            enhance=_make_enhance(vo_enabled=False, music_mode="track", volume=25),
            words=[Word(0.1, 0.6, "Hello")],
            clip_start=0.0,
            clip_end=1.5,
            source_path=src,
            source_seek_s=0.0,
            music_path=corrupt_mus,
            workdir=tmp_path / "corrupt_mus",
        )
    assert res is not None and res.wav_path.exists()
    assert any("continuing without music" in rec.message for rec in caplog.records)
