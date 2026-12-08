"""Voice-over provider registry for Mode 7 YouTube clip dubbing.

To add another API-key-based TTS provider, define a class implementing the
`VoiceoverProvider` protocol (`name: str` and
`synthesize(self, text, voice, style, language) -> tuple[bytes, str]` returning
RIFF WAV bytes and the model identifier) and register an instance in
`PROVIDERS` below.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.services.tts_voices import DEFAULT_VOICE, TTS_VOICES


@runtime_checkable
class VoiceoverProvider(Protocol):
    """Contract for voice-over synthesis backends."""

    name: str

    def synthesize(self, text: str, voice: str, style: str, language: str) -> tuple[bytes, str]:
        """Return (riff_wav_bytes, model_id) for the given text and options."""
        ...


class NineRouterGeminiProvider:
    """Gemini TTS routed through 9Router via `ai_video_tts.synthesize`."""

    name = "gemini-9router"

    def synthesize(self, text: str, voice: str, style: str, language: str) -> tuple[bytes, str]:
        from app.services.ai_video_tts import synthesize

        return synthesize(text, voice, style, language)


DEFAULT_PROVIDER = "gemini-9router"
PROVIDERS: dict[str, VoiceoverProvider] = {
    DEFAULT_PROVIDER: NineRouterGeminiProvider(),
}


def get_provider(name: str | None = None) -> VoiceoverProvider:
    """Return a registered voice-over provider, defaulting to DEFAULT_PROVIDER."""
    key = DEFAULT_PROVIDER if name is None else name
    if key not in PROVIDERS:
        raise ValueError(f"Unknown voiceover provider: {key!r}")
    return PROVIDERS[key]


def resolve_voice(voice: str | None) -> str:
    """Resolve 'auto'/empty to DEFAULT_VOICE or validate a key of TTS_VOICES."""
    cleaned = (voice or "").strip()
    if not cleaned or cleaned.lower() == "auto":
        return DEFAULT_VOICE
    if cleaned in TTS_VOICES:
        return cleaned
    raise ValueError(f"Unknown voice: {voice!r}")
