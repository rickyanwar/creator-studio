"""Pydantic v2 schema and defaults for Mode 7 YouTube clip enhancements."""

import logging
from typing import Optional

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.services.tts_voices import TTS_VOICES

logger = logging.getLogger(__name__)

LANGUAGES = (
    "Indonesian",
    "English",
    "Spanish",
    "Portuguese",
    "French",
    "German",
    "Italian",
    "Arabic",
    "Hindi",
    "Japanese",
    "Korean",
    "Thai",
    "Vietnamese",
    "Malay",
    "Turkish",
)
ORIGINAL_AUDIO = ("mute", "low")
MUSIC_MODES = ("off", "random", "track")
GLITCH_MODES = ("off", "cuts", "intro")
OVERLAY_POSITIONS = ("full", "top", "bottom")
OVERLAY_TIMINGS = ("start", "end", "loop")


def _require_in(value: str, allowed: tuple[str, ...], field_name: str) -> str:
    if value not in allowed:
        raise ValueError(f"{field_name} must be one of {allowed}, got {value!r}")
    return value


class VoiceoverCfg(BaseModel):
    enabled: bool = False
    language: str = "source"
    voice: str = "auto"
    original_audio: str = "mute"

    @field_validator("language")
    @classmethod
    def validate_language(cls, v: str) -> str:
        if v != "source" and v not in LANGUAGES:
            raise ValueError(f"language must be 'source' or one of {LANGUAGES}, got {v!r}")
        return v

    @field_validator("voice")
    @classmethod
    def validate_voice(cls, v: str) -> str:
        if v != "auto" and v not in TTS_VOICES:
            raise ValueError(f"voice must be 'auto' or a known TTS voice, got {v!r}")
        return v

    @field_validator("original_audio")
    @classmethod
    def validate_original_audio(cls, v: str) -> str:
        return _require_in(v, ORIGINAL_AUDIO, "original_audio")


class MusicCfg(BaseModel):
    mode: str = "off"
    asset_id: Optional[int] = None
    volume: int = Field(12, ge=0, le=40)

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        return _require_in(v, MUSIC_MODES, "music.mode")

    @model_validator(mode="after")
    def validate_track_asset_id(self) -> "MusicCfg":
        if self.mode == "track" and self.asset_id is None:
            raise ValueError("asset_id is required when music.mode is 'track'")
        return self


class OverlayCfg(BaseModel):
    asset_id: Optional[int] = None
    position: str = "full"
    timing: str = "start"

    @field_validator("position")
    @classmethod
    def validate_position(cls, v: str) -> str:
        return _require_in(v, OVERLAY_POSITIONS, "overlay.position")

    @field_validator("timing")
    @classmethod
    def validate_timing(cls, v: str) -> str:
        return _require_in(v, OVERLAY_TIMINGS, "overlay.timing")


class YtClipEnhance(BaseModel):
    voiceover: VoiceoverCfg = Field(default_factory=VoiceoverCfg)
    music: MusicCfg = Field(default_factory=MusicCfg)
    glitch: str = "off"
    overlay: OverlayCfg = Field(default_factory=OverlayCfg)

    @field_validator("glitch")
    @classmethod
    def validate_glitch(cls, v: str) -> str:
        return _require_in(v, GLITCH_MODES, "glitch")


def parse_enhance(raw) -> YtClipEnhance:
    """Parse a raw yt_clip_enhance value, returning defaults on None or invalid input."""
    if raw is None:
        return YtClipEnhance()
    if isinstance(raw, YtClipEnhance):
        return raw.model_copy(deep=True)
    try:
        return YtClipEnhance.model_validate(raw)
    except (ValidationError, TypeError) as exc:
        logger.warning("Invalid yt_clip_enhance payload %r: %s", raw, exc)
        return YtClipEnhance()
