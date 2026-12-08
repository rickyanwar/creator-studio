"""Unit tests for Mode 7 render task enhancement wiring (S5)."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.media_library import MediaLibraryItem
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.models.yt_videos import YtVideo
from app.services import video_captions, video_reframe, yt_clip_audio, yt_downloader
from app.services.video_reframe import ClipSpec, RenderResult
from app.services.yt_clip_audio import ClipAudio, VoiceoverError
from app.services.yt_transcript import Word
from app.tasks import yt_clip, yt_clip_render

sqlite3.register_adapter(list, json.dumps)


@pytest.fixture
def db_session_factory(monkeypatch, tmp_path):
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_ARRAY", lambda self, type_, **kw: "TEXT", raising=False)
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_JSONB", lambda self, type_, **kw: "TEXT", raising=False)
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (TargetFanpage, PublishJob, YtVideo, MediaLibraryItem):
        model.__table__.create(bind=engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)

    fake_settings = SimpleNamespace(
        storage_base_path=str(tmp_path / "storage"),
        storage_base_url="http://localhost/media",
        yt_private_path=str(tmp_path / "private"),
    )
    monkeypatch.setattr(yt_clip_render, "SessionLocal", Session)
    monkeypatch.setattr(yt_clip_render, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(yt_clip, "get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *a: False)

    try:
        yield Session
    finally:
        engine.dispose()


@pytest.fixture
def render_mocks(monkeypatch, tmp_path):
    src_video = tmp_path / "section.mp4"
    src_video.write_bytes(b"fake-video")
    orig_words = [
        Word(start=10.2, end=10.8, text="Hello"),
        Word(start=10.9, end=11.5, text="world"),
    ]
    monkeypatch.setattr(yt_clip_render, "_load_words", lambda db, job, workdir: (orig_words, SimpleNamespace(duration_s=60.0)))
    monkeypatch.setattr(
        yt_downloader,
        "download_clip_source",
        lambda db, video_id, start, end, dur, workdir: SimpleNamespace(path=src_video, offset_s=10.0),
    )

    specs: list[ClipSpec] = []

    def fake_render_clip(spec: ClipSpec) -> RenderResult:
        specs.append(spec)
        spec.out.parent.mkdir(parents=True, exist_ok=True)
        spec.out.write_bytes(b"mp4")
        thumb = spec.out.with_suffix(".jpg")
        thumb.write_bytes(b"jpg")
        return RenderResult(duration_s=spec.duration_s, thumbnail=thumb, shots=[(0.0, spec.duration_s, "track")])

    monkeypatch.setattr(video_reframe, "render_clip", fake_render_clip)
    return SimpleNamespace(specs=specs, orig_words=orig_words, src_video=src_video)


def _seed_job(Session, *, enhance=None, captions=True) -> tuple[int, int]:
    with Session() as db:
        fp = TargetFanpage(
            name="Test Brand",
            yt_clip_publish_mode=PublishMode.manual_review,
            yt_clip_captions=captions,
            yt_clip_watermark=False,
            yt_clip_enhance=enhance,
        )
        db.add(fp)
        db.flush()
        job = PublishJob(
            fanpage_id=fp.id,
            content_type=ContentType.youtube_clip,
            status=PublishJobStatus.pending_design,
            yt_video_id="dQw4w9WgXcQ",
            clip_start_s=10.0,
            clip_end_s=20.0,
        )
        db.add(job)
        db.commit()
        return fp.id, job.id


@pytest.mark.parametrize("enhance_cfg", [None, {}])
def test_render_all_off_matches_default_clipspec(db_session_factory, render_mocks, monkeypatch, enhance_cfg):
    _, job_id = _seed_job(db_session_factory, enhance=enhance_cfg)
    audio_returns = []
    real_build = yt_clip_audio.build_clip_audio

    def spy_build(*args, **kwargs):
        res = real_build(*args, **kwargs)
        audio_returns.append(res)
        return res

    monkeypatch.setattr(yt_clip_audio, "build_clip_audio", spy_build)
    yt_clip_render.render_youtube_clip(job_id)

    assert audio_returns == [None]
    assert len(render_mocks.specs) == 1
    spec = render_mocks.specs[0]
    expected_default = ClipSpec(
        src=spec.src,
        seek_s=spec.seek_s,
        duration_s=spec.duration_s,
        out=spec.out,
        ass_path=spec.ass_path,
        fonts_dir=spec.fonts_dir,
        watermark_png=spec.watermark_png,
        watermark_text=spec.watermark_text,
        action_mode=spec.action_mode,
    )
    assert spec == expected_default


def test_render_voiceover_translated_uses_caption_words_and_audio_path(db_session_factory, render_mocks, monkeypatch, tmp_path):
    _, job_id = _seed_job(
        db_session_factory,
        enhance={"voiceover": {"enabled": True, "language": "Indonesian", "voice": "Iapetus", "original_audio": "mute"}},
        captions=True,
    )
    wav_path = tmp_path / "dub.wav"
    wav_path.write_bytes(b"RIFF")
    translated_words = [Word(start=10.1, end=10.7, text="Halo"), Word(start=10.8, end=11.4, text="dunia")]

    monkeypatch.setattr(
        yt_clip_audio,
        "build_clip_audio",
        lambda *a, **kw: ClipAudio(wav_path=wav_path, caption_words=translated_words, tts_calls=1),
    )

    ass_calls = []
    real_write_ass = video_captions.write_ass

    def spy_write_ass(words, start, end, path, **kwargs):
        ass_calls.append(words)
        return real_write_ass(words, start, end, path, **kwargs)

    monkeypatch.setattr(video_captions, "write_ass", spy_write_ass)
    yt_clip_render.render_youtube_clip(job_id)

    assert ass_calls == [translated_words]
    assert len(render_mocks.specs) == 1
    spec = render_mocks.specs[0]
    assert spec.audio_path == wav_path
    assert spec.ass_path is not None


def test_render_music_track_existing_and_missing_file(db_session_factory, render_mocks, monkeypatch, tmp_path):
    music_file = tmp_path / "track.mp3"
    music_file.write_bytes(b"mp3")
    missing_file = tmp_path / "gone.mp3"

    with db_session_factory() as db:
        ok_item = MediaLibraryItem(
            kind="music", name="Track OK", file_path=str(music_file),
            url="http://localhost/media/library/music/track.mp3", duration_s=30.0, size_bytes=3,
        )
        gone_item = MediaLibraryItem(
            kind="music", name="Track Gone", file_path=str(missing_file),
            url="http://localhost/media/library/music/gone.mp3", duration_s=30.0, size_bytes=3,
        )
        db.add_all([ok_item, gone_item])
        db.commit()
        ok_id, gone_id = ok_item.id, gone_item.id

    seen_music_paths = []
    wav_out = tmp_path / "mixed.wav"
    wav_out.write_bytes(b"RIFF")

    def fake_build(db, *, music_path, **kwargs):
        seen_music_paths.append(music_path)
        return ClipAudio(wav_path=wav_out, caption_words=None, tts_calls=0) if music_path else None

    monkeypatch.setattr(yt_clip_audio, "build_clip_audio", fake_build)

    _, job_ok = _seed_job(db_session_factory, enhance={"music": {"mode": "track", "asset_id": ok_id, "volume": 15}})
    yt_clip_render.render_youtube_clip(job_ok)

    _, job_gone = _seed_job(db_session_factory, enhance={"music": {"mode": "track", "asset_id": gone_id, "volume": 15}})
    yt_clip_render.render_youtube_clip(job_gone)

    assert seen_music_paths == [music_file, None]
    assert len(render_mocks.specs) == 2
    assert render_mocks.specs[0].audio_path == wav_out
    assert render_mocks.specs[1].audio_path is None
    with db_session_factory() as db:
        assert db.get(PublishJob, job_gone).status == PublishJobStatus.pending_publish


def test_render_music_random_picks_existing_or_warns_empty(db_session_factory, render_mocks, monkeypatch, tmp_path):
    seen_music_paths = []
    wav_out = tmp_path / "mixed.wav"
    wav_out.write_bytes(b"RIFF")

    def fake_build(db, *, music_path, **kwargs):
        seen_music_paths.append(music_path)
        return ClipAudio(wav_path=wav_out, caption_words=None, tts_calls=0) if music_path else None

    monkeypatch.setattr(yt_clip_audio, "build_clip_audio", fake_build)

    _, job_empty = _seed_job(db_session_factory, enhance={"music": {"mode": "random", "volume": 12}})
    yt_clip_render.render_youtube_clip(job_empty)

    music_file = tmp_path / "rand.mp3"
    music_file.write_bytes(b"mp3")
    with db_session_factory() as db:
        db.add(MediaLibraryItem(
            kind="music", name="Random Track", file_path=str(music_file),
            url="http://localhost/media/library/music/rand.mp3", duration_s=25.0, size_bytes=3,
        ))
        db.commit()

    _, job_ok = _seed_job(db_session_factory, enhance={"music": {"mode": "random", "volume": 12}})
    yt_clip_render.render_youtube_clip(job_ok)

    assert seen_music_paths == [None, music_file]
    assert render_mocks.specs[0].audio_path is None
    assert render_mocks.specs[1].audio_path == wav_out


def test_render_overlay_valid_and_wrong_kind_ignored(db_session_factory, render_mocks, monkeypatch, tmp_path):
    overlay_file = tmp_path / "fx.mp4"
    overlay_file.write_bytes(b"fx")
    music_file = tmp_path / "bg.mp3"
    music_file.write_bytes(b"mp3")

    with db_session_factory() as db:
        ov = MediaLibraryItem(
            kind="overlay", name="Sparks", file_path=str(overlay_file),
            url="http://localhost/media/library/overlay/fx.mp4", duration_s=4.5, size_bytes=2,
        )
        wrong = MediaLibraryItem(
            kind="music", name="Not Overlay", file_path=str(music_file),
            url="http://localhost/media/library/music/bg.mp3", duration_s=20.0, size_bytes=3,
        )
        db.add_all([ov, wrong])
        db.commit()
        ov_id, wrong_id = ov.id, wrong.id

    monkeypatch.setattr(yt_clip_audio, "build_clip_audio", lambda *a, **kw: None)

    _, job_valid = _seed_job(
        db_session_factory,
        enhance={"overlay": {"asset_id": ov_id, "position": "bottom", "timing": "loop"}},
    )
    yt_clip_render.render_youtube_clip(job_valid)

    _, job_wrong = _seed_job(
        db_session_factory,
        enhance={"overlay": {"asset_id": wrong_id, "position": "top", "timing": "end"}},
    )
    yt_clip_render.render_youtube_clip(job_wrong)

    assert len(render_mocks.specs) == 2
    s_valid, s_wrong = render_mocks.specs
    assert s_valid.overlay_path == overlay_file
    assert s_valid.overlay_duration_s == 4.5
    assert s_valid.overlay_position == "bottom"
    assert s_valid.overlay_timing == "loop"

    assert s_wrong.overlay_path is None
    assert s_wrong.overlay_duration_s == 0.0


def test_render_glitch_cuts_passed_to_clipspec(db_session_factory, render_mocks, monkeypatch):
    monkeypatch.setattr(yt_clip_audio, "build_clip_audio", lambda *a, **kw: None)
    _, job_id = _seed_job(db_session_factory, enhance={"glitch": "cuts"})
    yt_clip_render.render_youtube_clip(job_id)

    assert len(render_mocks.specs) == 1
    assert render_mocks.specs[0].glitch == "cuts"


def test_voiceover_error_retries_then_fails_without_rendering(db_session_factory, render_mocks, monkeypatch):
    _, job_id = _seed_job(
        db_session_factory,
        enhance={"voiceover": {"enabled": True, "language": "Indonesian", "voice": "auto", "original_audio": "mute"}},
    )

    def fail_vo(*args, **kwargs):
        raise VoiceoverError("9Router TTS 503")

    monkeypatch.setattr(yt_clip_audio, "build_clip_audio", fail_vo)

    yt_clip_render.render_youtube_clip(job_id)
    with db_session_factory() as db:
        job = db.get(PublishJob, job_id)
        assert job.status == PublishJobStatus.pending_design
        assert job.attempt_count == 1
        assert job.last_error.startswith("voiceover:")

    yt_clip_render.render_youtube_clip(job_id)
    with db_session_factory() as db:
        job = db.get(PublishJob, job_id)
        assert job.status == PublishJobStatus.pending_design
        assert job.attempt_count == 2
        assert job.last_error.startswith("voiceover:")

    yt_clip_render.render_youtube_clip(job_id)
    with db_session_factory() as db:
        job = db.get(PublishJob, job_id)
        assert job.status == PublishJobStatus.failed
        assert job.attempt_count == 3
        assert job.last_error.startswith("voiceover:")

    assert render_mocks.specs == []
