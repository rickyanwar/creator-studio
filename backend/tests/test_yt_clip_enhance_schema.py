"""Tests for Mode 7 yt_clip_enhance Pydantic schema and parse_enhance helper."""

import logging

import pytest
from pydantic import ValidationError

from app.schemas.yt_clip_enhance import (
    GLITCH_MODES,
    LANGUAGES,
    MUSIC_MODES,
    ORIGINAL_AUDIO,
    OVERLAY_POSITIONS,
    OVERLAY_TIMINGS,
    MusicCfg,
    OverlayCfg,
    VoiceoverCfg,
    YtClipEnhance,
    parse_enhance,
)
from app.services.tts_voices import TTS_VOICES


def test_defaults_and_constants():
    assert len(LANGUAGES) == 15
    cfg = YtClipEnhance()
    assert cfg.voiceover.enabled is False
    assert cfg.voiceover.language == "source"
    assert cfg.voiceover.voice == "auto"
    assert cfg.voiceover.original_audio == "mute"
    assert cfg.music.mode == "off"
    assert cfg.music.asset_id is None
    assert cfg.music.volume == 12
    assert cfg.glitch == "off"
    assert cfg.overlay.asset_id is None
    assert cfg.overlay.position == "full"
    assert cfg.overlay.timing == "start"


def test_parse_enhance_none_and_valid():
    assert parse_enhance(None) == YtClipEnhance()
    raw = {
        "voiceover": {"enabled": True, "language": "Indonesian", "voice": "Iapetus", "original_audio": "low"},
        "music": {"mode": "track", "asset_id": 7, "volume": 25},
        "glitch": "cuts",
        "overlay": {"asset_id": 9, "position": "bottom", "timing": "loop"},
    }
    parsed = parse_enhance(raw)
    assert parsed.voiceover.enabled is True
    assert parsed.voiceover.language == "Indonesian"
    assert parsed.music.asset_id == 7
    assert parsed.glitch == "cuts"
    assert parsed.overlay.timing == "loop"

    existing = YtClipEnhance(glitch="intro")
    copied = parse_enhance(existing)
    assert copied == existing
    assert copied is not existing


@pytest.mark.parametrize(
    "bad_raw",
    [
        "not-a-dict",
        123,
        ["list"],
        {"glitch": "rainbow"},
        {"voiceover": {"language": "Klingon"}},
        {"voiceover": {"voice": "UnknownVoice"}},
        {"music": {"mode": "track", "asset_id": None}},
        {"music": {"volume": 99}},
    ],
)
def test_parse_enhance_invalid_returns_defaults_with_warning(bad_raw, caplog):
    with caplog.at_level(logging.WARNING):
        res = parse_enhance(bad_raw)
    assert res == YtClipEnhance()
    assert any("Invalid yt_clip_enhance payload" in r.message for r in caplog.records)


def test_language_validation():
    assert VoiceoverCfg(language="source").language == "source"
    for lang in LANGUAGES:
        assert VoiceoverCfg(language=lang).language == lang
    with pytest.raises(ValidationError):
        VoiceoverCfg(language="Dutch")


def test_voice_validation():
    assert VoiceoverCfg(voice="auto").voice == "auto"
    sample_voice = next(iter(TTS_VOICES))
    assert VoiceoverCfg(voice=sample_voice).voice == sample_voice
    with pytest.raises(ValidationError):
        VoiceoverCfg(voice="NotARealVoice")


def test_enum_validations():
    for val in ORIGINAL_AUDIO:
        assert VoiceoverCfg(original_audio=val).original_audio == val
    with pytest.raises(ValidationError):
        VoiceoverCfg(original_audio="loud")

    for val in MUSIC_MODES:
        kwargs = {"mode": val, "asset_id": 1} if val == "track" else {"mode": val}
        assert MusicCfg(**kwargs).mode == val
    with pytest.raises(ValidationError):
        MusicCfg(mode="shuffle")

    for val in GLITCH_MODES:
        assert YtClipEnhance(glitch=val).glitch == val
    with pytest.raises(ValidationError):
        YtClipEnhance(glitch="always")

    for val in OVERLAY_POSITIONS:
        assert OverlayCfg(position=val).position == val
    with pytest.raises(ValidationError):
        OverlayCfg(position="left")

    for val in OVERLAY_TIMINGS:
        assert OverlayCfg(timing=val).timing == val
    with pytest.raises(ValidationError):
        OverlayCfg(timing="middle")


def test_music_track_requires_asset_id_and_volume_bounds():
    with pytest.raises(ValidationError):
        MusicCfg(mode="track", asset_id=None)
    assert MusicCfg(mode="track", asset_id=10).asset_id == 10
    assert MusicCfg(mode="random", asset_id=None).mode == "random"

    assert MusicCfg(volume=0).volume == 0
    assert MusicCfg(volume=40).volume == 40
    with pytest.raises(ValidationError):
        MusicCfg(volume=-1)
    with pytest.raises(ValidationError):
        MusicCfg(volume=41)
