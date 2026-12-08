"""16:9 → 9:16 reframe + single-pass encode for Mode 7 clips.

Per shot (not per video): race footage has no faces, and a centre crop of a
car on track shows mostly tarmac, so a shot only gets a face-following crop
when a face genuinely dominates it:

  Pass 1 — analysis, cheap: decode the clip at 5 fps / 640 px, cut it into
  shots (HSV-histogram jumps), run YuNet on every sample. A face counts only
  if it's big (≥ 8 % of the frame height), confident, and still there in a
  neighbouring sample (single-sample detections are the false positives
  YuNet makes on dark textured areas).
    TRACK — a persistent face in ≥ 60 % of a shot's samples: a 9:16 crop
            follows the dominant face (sticky to the one being followed),
            smoothed (dead-zone + EMA), jumping straight to the new subject
            on a cut.
    CROP  — no dominant face (race footage, onboard/cockpit POV, crowds,
            game cutscenes), with action_mode "smart" (the default): a full-
            height 9:16 crop that follows where the MOTION is, pulled toward
            the middle. Static overlays (a game HUD, leaderboards, a webcam
            box) don't move, so they don't attract the crop; a cockpit POV
            stays centred on the halo/wheel/road. Smoothed like TRACK.
    FIT   — two big faces too far apart for one crop (or action_mode "fit",
            a per-fanpage choice): the whole frame, centred on a blurred,
            darkened copy of itself. Nothing is lost, but the footage only
            fills ~1/3 of the height — the user rejected that as the default
            for racing footage (2026-09-26).
  Shots under 1 s inherit the previous shot's mode (no flicker).

  Pass 2 — render: decode at 30 fps full-res (ffmpeg decodes, so variable
  frame-rate sources keep audio sync), compose each frame, and pipe it into
  ONE ffmpeg encode that also burns the captions and the watermark.

Verified on real clips 2026-09-25 (interview → TRACK following speaker and
host across cuts; press-conference sofa wide shot → FIT; F1 onboard/wide
race footage → all FIT). VPS, 2 CPUs: ~55-85 s per 60 s clip, ~1.2 GB peak.
"""

import json
import logging
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from app.services import video_fx

logger = logging.getLogger(__name__)

OUT_W, OUT_H = 1080, 1920   # kept for imports that reference these constants; render uses per-clip dims
FPS = 30
_SAMPLE_FPS = 5
_ANALYSIS_W = 640
_FACE_MIN_SCORE = 0.75
_FACE_MIN_H = 0.08
_BIG_FACE_H = 0.12
_CUT_THRESHOLD = 0.45
_TRACK_MIN_FRACTION = 0.6
_DEAD_ZONE = 0.03
_EMA_ALPHA = 0.35
_MOTION_W, _MOTION_H = 160, 90
_ENERGY_BINS = 64
_MOTION_MIN = 4.0 * _MOTION_H   # a column must change by ~4 grey levels/pixel to count as motion
_CENTER_SIGMA = 0.3             # centre prior width, as a fraction of the frame width
_CENTER_WEIGHT = 0.35           # pull toward the middle (all of it when nothing moves)
_ENERGY_EMA = 0.3
# Motion spread over more than this share of the frame's columns is CAMERA
# motion (a cockpit/onboard POV moving forward, a pan), not a subject: follow
# nothing, stay centred. Found on real F1 game footage (2026-09-26): following
# raw motion in a cockpit POV drifted the crop onto the nearest wall, because
# the closest scenery moves fastest.
_ACTIVE_LEVEL = 0.35
_CAMERA_MOTION_SPREAD = 0.5
# Watermark dimensions are proportional to OUT_W (1080) — scale to actual out_w at render time.
_WATERMARK_W_BASE = 130      # at 1080px wide
_WATERMARK_MARGIN_BASE = 42  # at 1080px wide
# Memory (measured on the VPS, 2026-09-25 — ~1.4 GB free there): the encoder
# first peaked at ~1.25 GB and the host OOM-killed it. Cause: -shortest (see
# _encoder_cmd). Also kept lean: frames piped as yuv420p (3 MB vs 6 MB bgr24),
# short input queues, 2 threads for x264 and the decoders (the worker is
# capped at 2 CPUs anyway).
_THREADS = "2"
# S2g: quality-based x264 (CRF 22, medium preset) — drops from ~9 Mbps to
# ~3-5 Mbps for similar perceptual quality. profile/level for Reels compat.
_X264 = ["-c:v", "libx264", "-preset", "medium", "-crf", "22",
         "-profile:v", "high", "-level:v", "4.1",
         "-pix_fmt", "yuv420p", "-threads", _THREADS]

# Reels minimum vertical resolution: 960px height (540×960 in 9:16).
_OUT_H_MIN = 960
# Maximum output height: 1920px — never upscale past the source.
_OUT_H_MAX = 1920


@dataclass(frozen=True)
class ClipSpec:
    src: Path
    seek_s: float            # where the clip starts inside `src`
    duration_s: float
    out: Path
    ass_path: Path | None = None
    fonts_dir: Path | None = None
    watermark_png: Path | None = None
    watermark_text: str | None = None
    action_mode: str = "smart"   # no-face shots: "smart" (motion-following crop) | "fit" (blur-fill)
    # Per-clip output dimensions (S2g). Defaults to the global constants so
    # existing callers that don't set these still work unchanged.
    out_w: int = OUT_W
    out_h: int = OUT_H
    glitch: str = "off"
    overlay_path: Path | None = None
    overlay_duration_s: float = 0.0
    overlay_position: str = "full"
    overlay_timing: str = "start"
    audio_path: Path | None = None


@dataclass(frozen=True)
class RenderResult:
    duration_s: float
    thumbnail: Path
    shots: list[tuple[float, float, str]]


def _probe_size(path: Path) -> tuple[int, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=60,
    ).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"])


def output_size(src_h: int) -> tuple[int, int]:
    """Compute the 9:16 output dimensions for a given source height.

    Rules (S2g):
    - out_h = even(min(1920, max(960, src_h))) — no upscaling past the source
      except at the 960px Reels minimum.
    - out_w = even(round(out_h * 9 / 16))

    Examples:
      src_h=2160 → out_h=1920, out_w=1080
      src_h=1440 → out_h=1440, out_w=810
      src_h=1080 → out_h=1080, out_w=608   (round(1080*9/16)=607.5 → 608)
      src_h=720  → out_h=960,  out_w=540   (minimum Reels height)
      src_h=480  → out_h=960,  out_w=540   (minimum Reels height)
    """
    raw_h = max(_OUT_H_MIN, min(_OUT_H_MAX, src_h))
    # Snap to even number (required by x264 yuv420p)
    even_h = raw_h if raw_h % 2 == 0 else raw_h + 1
    even_w = round(even_h * 9 / 16)
    if even_w % 2 != 0:
        even_w += 1
    return even_w, even_h


def _decode(spec: ClipSpec, w: int, h: int, vf: str):
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-threads", _THREADS, "-ss", f"{spec.seek_s:.3f}", "-t", f"{spec.duration_s:.3f}",
         "-i", str(spec.src), "-vf", vf, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE,
        # a decode we stop reading early (encoder failed) only ever reports
        # "Broken pipe" here; real decode failures surface as missing frames
        # (render_clip's sanity check)
        stderr=subprocess.DEVNULL,
    )
    size = w * h * 3
    try:
        while len(buf := proc.stdout.read(size)) == size:
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
    finally:
        proc.stdout.close()
        proc.wait()


# ── pass 1: analysis ─────────────────────────────────────────────────────────

def _analyse(spec: ClipSpec, src_w: int, src_h: int) -> tuple[list[np.ndarray], list[list[tuple]], list[np.ndarray]]:
    from app.services.design_images import _get_yunet_detector

    detector = _get_yunet_detector()
    aw, ah = _ANALYSIS_W, int(round(src_h * _ANALYSIS_W / src_w / 2) * 2)
    if detector is not None:
        detector.setInputSize((aw, ah))
    hists, faces, grays = [], [], []
    for frame in _decode(spec, aw, ah, f"fps={_SAMPLE_FPS},scale={aw}:{ah}"):
        grays.append(cv2.cvtColor(cv2.resize(frame, (_MOTION_W, _MOTION_H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY))
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [32, 32], [0, 180, 0, 256])
        hists.append(cv2.normalize(hist, hist).flatten())
        found = []
        if detector is not None:
            _, det = detector.detect(frame)
            for f in det if det is not None else []:
                x, y, fw, fh, score = float(f[0]), float(f[1]), float(f[2]), float(f[3]), float(f[-1])
                if score >= _FACE_MIN_SCORE and fh / ah >= _FACE_MIN_H:
                    found.append(((x + fw / 2) / aw, (y + fh / 2) / ah, fw / aw, fh / ah))
        faces.append(found)
    return hists, faces, grays


def _shots(hists: list[np.ndarray]) -> list[tuple[int, int]]:
    cuts = [0] + [
        i for i in range(1, len(hists))
        if cv2.compareHist(hists[i - 1], hists[i], cv2.HISTCMP_BHATTACHARYYA) > _CUT_THRESHOLD
    ] + [len(hists)]
    return [(a, b) for a, b in zip(cuts, cuts[1:]) if b > a]


def _persistent(faces: list[list[tuple]], i: int) -> list[tuple]:
    return [
        f for f in faces[i]
        if any(
            0 <= j < len(faces) and any(abs(f[0] - g[0]) < 0.08 and abs(f[1] - g[1]) < 0.1 for g in faces[j])
            for j in (i - 1, i + 1)
        )
    ]


def _shot_modes(shots: list[tuple[int, int]], faces: list[list[tuple]], crop_frac: float, action_mode: str) -> list[str]:
    modes = []
    for a, b in shots:
        with_face = two_far = 0
        for i in range(a, b):
            pf = _persistent(faces, i)
            if not pf:
                continue
            with_face += 1
            big = sorted((f for f in pf if f[3] >= _BIG_FACE_H), key=lambda f: -f[3])[:2]
            if len(big) == 2 and abs(big[0][0] - big[1][0]) > crop_frac * 0.8:
                two_far += 1
        far_apart = with_face > 0 and two_far / with_face >= 0.5
        if with_face / (b - a) >= _TRACK_MIN_FRACTION and not far_apart:
            modes.append("TRACK")
        elif action_mode == "smart" and not far_apart:
            modes.append("CROP")
        else:
            modes.append("FIT")
    for k, (a, b) in enumerate(shots):
        if k and b - a < _SAMPLE_FPS:
            modes[k] = modes[k - 1]
    return modes


def _track_centres(shots, modes, faces) -> list[float]:
    centre = [0.5] * len(faces)
    for (a, b), mode in zip(shots, modes):
        if mode != "TRACK":
            continue
        cur, last_target = None, 0.5
        for i in range(a, b):
            pf = _persistent(faces, i) or faces[i]
            if pf:
                last_target = max(pf, key=lambda f: f[3] - (abs(f[0] - cur) * 0.5 if cur is not None else 0))[0]
            if cur is None:
                cur = last_target
            elif abs(last_target - cur) > _DEAD_ZONE:
                cur += (last_target - cur) * _EMA_ALPHA
            centre[i] = cur
    return centre


def _column_energy(prev: np.ndarray, cur: np.ndarray) -> np.ndarray:
    """How much each vertical strip of the frame changed between two samples."""
    diff = cv2.GaussianBlur(cv2.absdiff(prev, cur), (0, 0), 1.5).astype(np.float32)
    cols = diff.sum(axis=0, keepdims=True)
    return cv2.resize(cols, (_ENERGY_BINS, 1), interpolation=cv2.INTER_AREA).ravel()


def _crop_centres(shots, modes, grays, crop_frac: float, centre: list[float]) -> list[float]:
    """Horizontal crop centre per sample for CROP shots: the 9:16-wide window
    holding the most motion (a column-energy profile of sample-to-sample
    differences, never across a cut), blended with a centre prior so an idle
    or ambiguous shot sits in the middle. Motion spread across most of the
    frame is the camera moving, not a subject, and is ignored (centre). The
    per-sample score is smoothed over time, then the centre gets the same
    dead-zone + EMA as TRACK."""
    x = (np.arange(_ENERGY_BINS) + 0.5) / _ENERGY_BINS
    prior = np.exp(-0.5 * ((x - 0.5) / _CENTER_SIGMA) ** 2).astype(np.float32)
    win = max(1, round(crop_frac * _ENERGY_BINS))
    kernel = np.ones(win, np.float32)
    for (a, b), mode in zip(shots, modes):
        if mode != "CROP":
            continue
        smooth, cur = None, None
        for i in range(a, b):
            j = i if i > a else min(a + 1, b - 1)   # a shot's first sample looks forward
            energy = _column_energy(grays[j - 1], grays[j]) if j > a else np.zeros(_ENERGY_BINS, np.float32)
            peak = float(energy.max())
            motion = energy / peak if peak > _MOTION_MIN else np.zeros_like(energy)
            if float((motion > _ACTIVE_LEVEL).mean()) > _CAMERA_MOTION_SPREAD:
                motion = np.zeros_like(motion)   # camera motion → centre
            score = (1 - _CENTER_WEIGHT) * motion + _CENTER_WEIGHT * prior
            smooth = score if smooth is None else smooth + (score - smooth) * _ENERGY_EMA
            target = (int(np.argmax(np.convolve(smooth, kernel, mode="valid"))) + win / 2) / _ENERGY_BINS
            if cur is None:
                cur = target
            elif abs(target - cur) > _DEAD_ZONE:
                cur += (target - cur) * _EMA_ALPHA
            centre[i] = cur
    return centre


# ── pass 2: compose + encode ─────────────────────────────────────────────────

def _compose_fit(frame: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    h, w = frame.shape[:2]
    fg_h = int(round(out_w * h / w / 2) * 2)
    fg = cv2.resize(frame, (out_w, fg_h), interpolation=cv2.INTER_AREA)
    crop_w = int(h * out_w / out_h)
    x0 = (w - crop_w) // 2
    bg = cv2.resize(frame[:, x0:x0 + crop_w], (out_w // 8, out_h // 8), interpolation=cv2.INTER_AREA)
    bg = cv2.GaussianBlur(bg, (0, 0), 6)
    bg = cv2.resize((bg * 0.55).astype(np.uint8), (out_w, out_h), interpolation=cv2.INTER_LINEAR)
    y0 = (out_h - fg_h) // 2
    bg[y0:y0 + fg_h] = fg
    return bg


def _compose_track(frame: np.ndarray, centre: float, out_w: int, out_h: int) -> np.ndarray:
    h, w = frame.shape[:2]
    crop_w = int(h * out_w / out_h)
    x0 = max(0, min(w - crop_w, int(round(centre * w - crop_w / 2))))
    return cv2.resize(frame[:, x0:x0 + crop_w], (out_w, out_h), interpolation=cv2.INTER_CUBIC)


def _filter_path(p: Path) -> str:
    return "'" + str(p).replace("\\", "/").replace("'", "") + "'"


_OVERLAY_POSITIONS = ("full", "top", "bottom")
_OVERLAY_TIMINGS = ("start", "end", "loop")


def _overlay_filters(spec: ClipSpec, ov_index: int, label: str) -> tuple[list[str], str]:
    ow, oh = spec.out_w, spec.out_h
    offset = max(0.0, spec.duration_s - spec.overlay_duration_s)
    pts = f"setpts=PTS-STARTPTS+{offset:.3f}/TB," if spec.overlay_timing == "end" else ""
    if spec.overlay_position == "full":
        scale_crop = f"scale={ow}:{oh}:force_original_aspect_ratio=increase,crop={ow}:{oh}"
        y = "0"
    else:
        scale_crop = f"scale={ow}:-2"
        y = "0" if spec.overlay_position == "top" else "H-h"
    return [
        f"[{ov_index}:v]{pts}{scale_crop},chromakey=0x00FF00:0.18:0.08,format=yuva420p[ovk]",
        f"[{label}][ovk]overlay=0:{y}:eof_action=pass[vo]",
    ], "vo"


def _extra_inputs(spec: ClipSpec) -> tuple[list[str], int | None, int | None, int | None]:
    args: list[str] = []
    next_index = 2
    ov_index = wm_index = audio_index = None
    if spec.overlay_path:
        ov_index = next_index
        next_index += 1
        args += ["-stream_loop", "-1", "-i", str(spec.overlay_path)] if spec.overlay_timing == "loop" else ["-i", str(spec.overlay_path)]
    if spec.watermark_png:
        wm_index = next_index
        next_index += 1
        args += ["-i", str(spec.watermark_png)]
    if spec.audio_path:
        audio_index = next_index
        next_index += 1
        args += ["-i", str(spec.audio_path)]
    return args, ov_index, wm_index, audio_index


def _audio_output_args(spec: ClipSpec, audio_index: int | None) -> list[str]:
    audio_map = f"{audio_index}:a" if audio_index is not None else "1:a?"
    audio_filter = ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ac", "2"] if audio_index is not None else []
    # Bounded with -t, NOT -shortest: in ffmpeg 7.1, -shortest with the seeked
    # audio input made the encoder buffer ~900 MB extra (measured: 1.25 GB vs
    # 379 MB for the same encode with -t).
    # S2g: 128k audio (down from 160k), +faststart for streaming.
    return ["-map", audio_map, *_X264, *audio_filter, "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
            "-t", f"{spec.duration_s:.3f}", "-movflags", "+faststart", str(spec.out)]


def _encoder_cmd(spec: ClipSpec) -> list[str]:
    if spec.overlay_position not in _OVERLAY_POSITIONS:
        raise ValueError(f"Unknown overlay_position: {spec.overlay_position!r}")
    if spec.overlay_timing not in _OVERLAY_TIMINGS:
        raise ValueError(f"Unknown overlay_timing: {spec.overlay_timing!r}")

    ow, oh = spec.out_w, spec.out_h
    # Watermark dimensions proportional to output width (base = 1080px).
    wm_w = max(1, round(_WATERMARK_W_BASE * ow / OUT_W))
    wm_margin = max(1, round(_WATERMARK_MARGIN_BASE * ow / OUT_W))
    # Drawtext fontsize scales proportionally too.
    fontsize = max(16, round(34 * ow / OUT_W))

    cmd = ["ffmpeg", "-v", "error", "-y", "-filter_threads", "1",
           "-thread_queue_size", "4", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{ow}x{oh}",
           "-r", str(FPS), "-i", "-",
           "-thread_queue_size", "64", "-ss", f"{spec.seek_s:.3f}", "-t", f"{spec.duration_s:.3f}", "-i", str(spec.src)]
    extra_args, ov_index, wm_index, audio_index = _extra_inputs(spec)
    cmd += extra_args

    chain, label = [], "0:v"
    if ov_index is not None:
        ov_chain, label = _overlay_filters(spec, ov_index, label)
        chain.extend(ov_chain)
    if spec.ass_path:
        fonts = f":fontsdir={_filter_path(spec.fonts_dir)}" if spec.fonts_dir else ""
        chain.append(f"[{label}]ass=filename={_filter_path(spec.ass_path)}{fonts}[vc]")
        label = "vc"
    if wm_index is not None:
        chain.append(f"[{wm_index}:v]scale={wm_w}:-1,format=rgba,colorchannelmixer=aa=0.9[wm]")
        chain.append(f"[{label}][wm]overlay=W-w-{wm_margin}:{wm_margin + 40}[vw]")
        label = "vw"
    elif spec.watermark_text and spec.fonts_dir:
        text = spec.watermark_text.replace("\\", "").replace("'", "").replace(":", "\\:")[:40]
        font = spec.fonts_dir / "Poppins-Black.ttf"
        chain.append(
            f"[{label}]drawtext=fontfile={_filter_path(font)}:text='{text}':fontsize={fontsize}:fontcolor=white@0.85"
            f":shadowcolor=black@0.6:shadowx=2:shadowy=2:x=w-tw-{wm_margin}:y={wm_margin + 40}[vw]"
        )
        label = "vw"
    if chain:
        cmd += ["-filter_complex", ";".join(chain), "-map", f"[{label}]"]
    else:
        cmd += ["-map", "0:v"]
    return cmd + _audio_output_args(spec, audio_index)


def _render_frames(
    spec: ClipSpec,
    src_w: int,
    src_h: int,
    sample_modes: list[str],
    centres: list[float],
    glitch_windows: Sequence[tuple[float, float]] = (),
) -> None:
    ow, oh = spec.out_w, spec.out_h
    enc = subprocess.Popen(_encoder_cmd(spec), stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    last = len(sample_modes) - 1
    rng = np.random.default_rng(1234)
    try:
        for n, frame in enumerate(_decode(spec, src_w, src_h, f"fps={FPS}")):
            pos = n * _SAMPLE_FPS / FPS
            s = min(last, int(pos))
            if sample_modes[s] in ("TRACK", "CROP"):
                nxt = min(last, s + 1)
                c = centres[s] + (centres[nxt] - centres[s]) * (pos - s) if sample_modes[nxt] == sample_modes[s] else centres[s]
                out = _compose_track(frame, c, ow, oh)
            else:
                out = _compose_fit(frame, ow, oh)
            if glitch_windows:
                strength = video_fx.in_windows(n / FPS, glitch_windows)
                if strength > 0:
                    out = video_fx.apply_glitch(out, strength, rng)
            enc.stdin.write(cv2.cvtColor(out, cv2.COLOR_BGR2YUV_I420).tobytes())
    except BrokenPipeError:
        pass
    finally:
        enc.stdin.close()
        err = enc.stderr.read().decode(errors="replace")
        enc.wait()
    if enc.returncode != 0:
        raise RuntimeError(f"ffmpeg encode failed ({enc.returncode}): {err[-800:]}")


def _probe_output(path: Path) -> tuple[float, bool, tuple[int, int]]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=60,
    ).stdout
    d = json.loads(out)
    video = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in d.get("streams", []))
    return float(d.get("format", {}).get("duration") or 0), has_audio, (video.get("width", 0), video.get("height", 0))


def render_clip(spec: ClipSpec) -> RenderResult:
    """Analyse, reframe and encode one clip. Raises RuntimeError if the
    output fails its sanity check (duration, audio, resolution)."""
    src_w, src_h = _probe_size(spec.src)
    # S2g: compute per-clip output dimensions from the source height; no upscaling
    # past the source (except for the 960px Reels minimum).
    clip_out_w, clip_out_h = output_size(src_h)
    # Rebuild spec with the computed dimensions (frozen dataclass → replace).
    import dataclasses
    spec = dataclasses.replace(spec, out_w=clip_out_w, out_h=clip_out_h)

    hists, faces, grays = _analyse(spec, src_w, src_h)
    if not hists:
        raise RuntimeError("no frames decoded from the source clip")
    shots = _shots(hists)
    crop_frac = (src_h * clip_out_w / clip_out_h) / src_w
    modes = _shot_modes(shots, faces, crop_frac, spec.action_mode)
    centres = _crop_centres(shots, modes, grays, crop_frac, _track_centres(shots, modes, faces))
    sample_modes = [""] * len(hists)
    for (a, b), m in zip(shots, modes):
        sample_modes[a:b] = [m] * (b - a)
    shot_list = [(a / _SAMPLE_FPS, b / _SAMPLE_FPS, m) for (a, b), m in zip(shots, modes)]
    windows = video_fx.glitch_windows(spec.glitch, shot_list, spec.duration_s)
    _render_frames(spec, src_w, src_h, sample_modes, centres, glitch_windows=windows)

    duration, has_audio, size = _probe_output(spec.out)
    if abs(duration - spec.duration_s) > 1.5 or size != (clip_out_w, clip_out_h) or not has_audio:
        raise RuntimeError(
            f"clip failed its sanity check: {duration:.1f}s (want {spec.duration_s:.1f}s), "
            f"{size[0]}x{size[1]} (want {clip_out_w}x{clip_out_h}), audio={has_audio}"
        )
    thumb = spec.out.with_suffix(".jpg")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{min(duration / 3, 8):.2f}", "-i", str(spec.out),
         "-frames:v", "1", "-q:v", "3", str(thumb)],
        check=True, timeout=60,
    )
    logger.info("video_reframe: %s — %d shots (%s), %.1fs, %dx%d", spec.out.name, len(shots),
                ", ".join(f"{m}" for *_, m in shot_list[:12]), duration, clip_out_w, clip_out_h)
    return RenderResult(duration_s=duration, thumbnail=thumb, shots=shot_list)
