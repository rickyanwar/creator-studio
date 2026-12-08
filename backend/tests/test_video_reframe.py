"""Unit tests for S2g — video_reframe.py encoder settings and output size.

Tests run without ffmpeg — we only check the generated command list and
the pure output_size() function.
pytest -q backend/tests/test_video_reframe.py
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from app.services.video_reframe import (
    OUT_H,
    OUT_W,
    ClipSpec,
    _encoder_cmd,
    _probe_output,
    output_size,
    render_clip,
)


# ── output_size ───────────────────────────────────────────────────────────────

class TestOutputSize:
    """S2g rule: out_h = even(min(1920, max(960, src_h))), out_w = even(round(out_h*9/16))."""

    def test_2160p_capped_at_1920(self):
        w, h = output_size(2160)
        assert h == 1920
        assert w == 1080   # round(1920*9/16) = 1080

    def test_1440p_no_cap(self):
        w, h = output_size(1440)
        assert h == 1440
        assert w == 810    # round(1440*9/16) = 810

    def test_1080p(self):
        w, h = output_size(1080)
        assert h == 1080
        # round(1080 * 9 / 16) = round(607.5) = 608
        assert w == 608

    def test_720p_minimum(self):
        # 720 < 960 minimum → out_h = 960
        w, h = output_size(720)
        assert h == 960
        assert w == 540    # round(960*9/16) = 540

    def test_480p_minimum(self):
        # 480 < 960 minimum → out_h = 960
        w, h = output_size(480)
        assert h == 960
        assert w == 540

    def test_even_dimensions(self):
        # All outputs must be even (required by yuv420p)
        for src_h in [480, 720, 1080, 1440, 2160, 961, 1081]:
            w, h = output_size(src_h)
            assert w % 2 == 0, f"w={w} not even for src_h={src_h}"
            assert h % 2 == 0, f"h={h} not even for src_h={src_h}"

    def test_never_upscales_above_source(self):
        # For any source height ≥ 960, out_h must never exceed src_h.
        for src_h in [960, 1000, 1080, 1440, 1920, 2160]:
            _, h = output_size(src_h)
            assert h <= src_h or h == 960, f"upscaled for src_h={src_h}: got h={h}"

    def test_exact_1920_source_stays_1920(self):
        w, h = output_size(1920)
        assert h == 1920
        assert w == 1080


# ── _encoder_cmd ──────────────────────────────────────────────────────────────

def _make_spec(out_w=OUT_W, out_h=OUT_H) -> ClipSpec:
    return ClipSpec(
        src=Path("/tmp/src.mp4"),
        seek_s=0.0,
        duration_s=60.0,
        out=Path("/tmp/out.mp4"),
        out_w=out_w,
        out_h=out_h,
    )


class TestEncoderCmd:
    """S2g encoder settings: CRF 22, preset medium, 128k, faststart."""

    def _cmd(self, **kwargs) -> list[str]:
        return _encoder_cmd(_make_spec(**kwargs))

    def test_crf_22(self):
        cmd = self._cmd()
        assert "-crf" in cmd
        idx = cmd.index("-crf")
        assert cmd[idx + 1] == "22"

    def test_preset_medium(self):
        cmd = self._cmd()
        assert "-preset" in cmd
        idx = cmd.index("-preset")
        assert cmd[idx + 1] == "medium"

    def test_profile_high(self):
        cmd = self._cmd()
        assert "-profile:v" in cmd
        idx = cmd.index("-profile:v")
        assert cmd[idx + 1] == "high"

    def test_level_4_1(self):
        cmd = self._cmd()
        assert "-level:v" in cmd
        idx = cmd.index("-level:v")
        assert cmd[idx + 1] == "4.1"

    def test_audio_128k(self):
        cmd = self._cmd()
        assert "-b:a" in cmd
        idx = cmd.index("-b:a")
        assert cmd[idx + 1] == "128k"

    def test_faststart(self):
        cmd = self._cmd()
        assert "-movflags" in cmd
        idx = cmd.index("-movflags")
        assert "+faststart" in cmd[idx + 1]

    def test_no_fixed_video_bitrate(self):
        # S2g: quality-based, no -b:v or -maxrate
        cmd = self._cmd()
        assert "-b:v" not in cmd
        assert "-maxrate" not in cmd

    def test_size_flag_matches_spec(self):
        cmd = _encoder_cmd(_make_spec(out_w=810, out_h=1440))
        assert "-s" in cmd
        idx = cmd.index("-s")
        assert cmd[idx + 1] == "810x1440"

    def test_default_size_1080x1920(self):
        cmd = self._cmd()
        assert "-s" in cmd
        idx = cmd.index("-s")
        assert cmd[idx + 1] == "1080x1920"

    def test_no_shortest_flag(self):
        # -shortest caused ~900 MB extra RAM (measured 2026-09-25)
        cmd = self._cmd()
        assert "-shortest" not in cmd

    def test_libx264_codec(self):
        cmd = self._cmd()
        assert "libx264" in cmd

    def test_yuv420p_pixel_format(self):
        cmd = self._cmd()
        assert "-pix_fmt" in cmd
        idx = cmd.index("-pix_fmt")
        assert cmd[idx + 1] == "yuv420p"

    def test_48khz_sample_rate(self):
        cmd = self._cmd()
        assert "-ar" in cmd
        idx = cmd.index("-ar")
        assert cmd[idx + 1] == "48000"


# ── S3: regression, overlay, external audio, real render ──────────────────────

class TestEncoderCmdRegressionAndEnhance:
    """Byte-identical regression + overlay/audio command generation."""

    def test_defaults_with_captions_and_watermark_png_byte_identical(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=12.5,
            duration_s=30.0,
            out=Path("/tmp/out.mp4"),
            ass_path=Path("/tmp/sub.ass"),
            fonts_dir=Path("/tmp/fonts"),
            watermark_png=Path("/tmp/wm.png"),
        )
        expected = [
            "ffmpeg", "-v", "error", "-y", "-filter_threads", "1",
            "-thread_queue_size", "4", "-f", "rawvideo", "-pix_fmt", "yuv420p",
            "-s", "1080x1920", "-r", "30", "-i", "-",
            "-thread_queue_size", "64", "-ss", "12.500", "-t", "30.000",
            "-i", "/tmp/src.mp4", "-i", "/tmp/wm.png",
            "-filter_complex",
            "[0:v]ass=filename='/tmp/sub.ass':fontsdir='/tmp/fonts'[vc];"
            "[2:v]scale=130:-1,format=rgba,colorchannelmixer=aa=0.9[wm];"
            "[vc][wm]overlay=W-w-42:82[vw]",
            "-map", "[vw]", "-map", "1:a?",
            "-c:v", "libx264", "-preset", "medium", "-crf", "22",
            "-profile:v", "high", "-level:v", "4.1", "-pix_fmt", "yuv420p",
            "-threads", "2", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
            "-t", "30.000", "-movflags", "+faststart", "/tmp/out.mp4",
        ]
        assert _encoder_cmd(spec) == expected

    def test_defaults_with_captions_and_watermark_text_byte_identical(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=12.5,
            duration_s=30.0,
            out=Path("/tmp/out.mp4"),
            ass_path=Path("/tmp/sub.ass"),
            fonts_dir=Path("/tmp/fonts"),
            watermark_text="My Brand",
        )
        expected = [
            "ffmpeg", "-v", "error", "-y", "-filter_threads", "1",
            "-thread_queue_size", "4", "-f", "rawvideo", "-pix_fmt", "yuv420p",
            "-s", "1080x1920", "-r", "30", "-i", "-",
            "-thread_queue_size", "64", "-ss", "12.500", "-t", "30.000",
            "-i", "/tmp/src.mp4",
            "-filter_complex",
            "[0:v]ass=filename='/tmp/sub.ass':fontsdir='/tmp/fonts'[vc];"
            "[vc]drawtext=fontfile='/tmp/fonts/Poppins-Black.ttf':text='My Brand':"
            "fontsize=34:fontcolor=white@0.85:shadowcolor=black@0.6:shadowx=2:shadowy=2:"
            "x=w-tw-42:y=82[vw]",
            "-map", "[vw]", "-map", "1:a?",
            "-c:v", "libx264", "-preset", "medium", "-crf", "22",
            "-profile:v", "high", "-level:v", "4.1", "-pix_fmt", "yuv420p",
            "-threads", "2", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
            "-t", "30.000", "-movflags", "+faststart", "/tmp/out.mp4",
        ]
        assert _encoder_cmd(spec) == expected

    def test_overlay_full_start_with_captions_and_watermark_shifts_index(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=0.0,
            duration_s=20.0,
            out=Path("/tmp/out.mp4"),
            ass_path=Path("/tmp/sub.ass"),
            fonts_dir=Path("/tmp/fonts"),
            watermark_png=Path("/tmp/wm.png"),
            overlay_path=Path("/tmp/ov.mp4"),
            overlay_duration_s=4.0,
            overlay_position="full",
            overlay_timing="start",
        )
        cmd = _encoder_cmd(spec)
        # Inputs order: 0=-, 1=src, 2=overlay, 3=watermark
        inputs = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-i"]
        assert inputs == ["-", "/tmp/src.mp4", "/tmp/ov.mp4", "/tmp/wm.png"]

        fc = cmd[cmd.index("-filter_complex") + 1]
        parts = fc.split(";")
        assert parts == [
            "[2:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            "chromakey=0x00FF00:0.18:0.08,format=yuva420p[ovk]",
            "[0:v][ovk]overlay=0:0:eof_action=pass[vo]",
            "[vo]ass=filename='/tmp/sub.ass':fontsdir='/tmp/fonts'[vc]",
            "[3:v]scale=130:-1,format=rgba,colorchannelmixer=aa=0.9[wm]",
            "[vc][wm]overlay=W-w-42:82[vw]",
        ]
        assert cmd[cmd.index("-map") + 1] == "[vw]"

    def test_overlay_bottom_end_timing(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=0.0,
            duration_s=15.0,
            out=Path("/tmp/out.mp4"),
            overlay_path=Path("/tmp/ov.mp4"),
            overlay_duration_s=3.5,
            overlay_position="bottom",
            overlay_timing="end",
        )
        cmd = _encoder_cmd(spec)
        assert "-stream_loop" not in cmd
        fc = cmd[cmd.index("-filter_complex") + 1]
        assert fc == (
            "[2:v]setpts=PTS-STARTPTS+11.500/TB,scale=1080:-2,chromakey=0x00FF00:0.18:0.08,format=yuva420p[ovk];"
            "[0:v][ovk]overlay=0:H-h:eof_action=pass[vo]"
        )

    def test_overlay_top_loop_timing(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=0.0,
            duration_s=15.0,
            out=Path("/tmp/out.mp4"),
            overlay_path=Path("/tmp/ov.mp4"),
            overlay_position="top",
            overlay_timing="loop",
        )
        cmd = _encoder_cmd(spec)
        ov_i = cmd.index("/tmp/ov.mp4")
        assert cmd[ov_i - 3 : ov_i + 1] == ["-stream_loop", "-1", "-i", "/tmp/ov.mp4"]
        fc = cmd[cmd.index("-filter_complex") + 1]
        assert fc == (
            "[2:v]scale=1080:-2,chromakey=0x00FF00:0.18:0.08,format=yuva420p[ovk];"
            "[0:v][ovk]overlay=0:0:eof_action=pass[vo]"
        )

    def test_invalid_overlay_position_or_timing_raises(self):
        with pytest.raises(ValueError):
            _encoder_cmd(_make_spec().__class__(
                src=Path("/tmp/src.mp4"), seek_s=0.0, duration_s=10.0, out=Path("/tmp/out.mp4"),
                overlay_path=Path("/tmp/ov.mp4"), overlay_position="center",
            ))
        with pytest.raises(ValueError):
            _encoder_cmd(_make_spec().__class__(
                src=Path("/tmp/src.mp4"), seek_s=0.0, duration_s=10.0, out=Path("/tmp/out.mp4"),
                overlay_path=Path("/tmp/ov.mp4"), overlay_timing="middle",
            ))

    def test_audio_path_maps_right_index_and_adds_loudnorm(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=0.0,
            duration_s=12.0,
            out=Path("/tmp/out.mp4"),
            overlay_path=Path("/tmp/ov.mp4"),
            watermark_png=Path("/tmp/wm.png"),
            audio_path=Path("/tmp/mix.wav"),
        )
        cmd = _encoder_cmd(spec)
        inputs = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-i"]
        assert inputs == ["-", "/tmp/src.mp4", "/tmp/ov.mp4", "/tmp/wm.png", "/tmp/mix.wav"]
        assert "1:a?" not in cmd
        assert "4:a" in cmd
        aac_idx = cmd.index("aac")
        assert cmd[aac_idx - 5 : aac_idx + 1] == [
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ac", "2", "-c:a", "aac",
        ]

    def test_audio_path_only_maps_index_2(self):
        spec = ClipSpec(
            src=Path("/tmp/src.mp4"),
            seek_s=0.0,
            duration_s=12.0,
            out=Path("/tmp/out.mp4"),
            audio_path=Path("/tmp/mix.wav"),
        )
        cmd = _encoder_cmd(spec)
        assert "2:a" in cmd
        assert "1:a?" not in cmd
        assert "-af" in cmd
        assert "loudnorm=I=-14:TP=-1.5:LRA=11" in cmd

    def test_real_render_with_glitch_overlay_and_audio(self, tmp_path: Path):
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            pytest.skip("ffmpeg/ffprobe not installed")

        src_mp4 = tmp_path / "src.mp4"
        overlay_mp4 = tmp_path / "overlay.mp4"
        audio_wav = tmp_path / "audio.wav"
        out_mp4 = tmp_path / "out.mp4"

        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-t", "2.000", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(src_mp4),
            ],
            check=True,
            timeout=60,
        )
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "color=c=0x00FF00:s=320x180:d=1:r=30",
                "-vf", "drawbox=x=80:y=40:w=160:h=100:color=red:t=fill",
                "-t", "1.000", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                str(overlay_mp4),
            ],
            check=True,
            timeout=60,
        )
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-t", "2.000", "-ar", "48000", "-ac", "1",
                str(audio_wav),
            ],
            check=True,
            timeout=60,
        )

        res = render_clip(
            ClipSpec(
                src=src_mp4,
                seek_s=0.0,
                duration_s=2.0,
                out=out_mp4,
                glitch="cuts",
                overlay_path=overlay_mp4,
                overlay_duration_s=1.0,
                overlay_position="bottom",
                overlay_timing="start",
                audio_path=audio_wav,
            )
        )
        assert out_mp4.exists()
        assert res.thumbnail.exists()
        dur, has_audio, _ = _probe_output(out_mp4)
        assert has_audio is True
        assert abs(dur - 2.0) <= 0.3
