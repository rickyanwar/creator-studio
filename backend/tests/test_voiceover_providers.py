import pytest

from app.services import ai_video_tts
from app.services.tts_voices import DEFAULT_VOICE, TTS_VOICES
from app.services.voiceover_providers import (
    DEFAULT_PROVIDER,
    PROVIDERS,
    NineRouterGeminiProvider,
    VoiceoverProvider,
    get_provider,
    resolve_voice,
)


@pytest.mark.parametrize("voice", ["auto", "AUTO", "", "   ", None])
def test_resolve_voice_auto_or_empty(voice):
    assert resolve_voice(voice) == DEFAULT_VOICE == "Iapetus"


def test_resolve_voice_known():
    for name in ("Achernar", "Charon", "Iapetus", "Zephyr"):
        assert name in TTS_VOICES
        assert resolve_voice(name) == name


@pytest.mark.parametrize("voice", ["UnknownVoice", "iapetus", "robot"])
def test_resolve_voice_unknown_raises(voice):
    with pytest.raises(ValueError):
        resolve_voice(voice)


def test_get_provider_default_and_named():
    default_p = get_provider()
    assert default_p.name == DEFAULT_PROVIDER
    assert isinstance(default_p, VoiceoverProvider)
    assert get_provider(DEFAULT_PROVIDER) is PROVIDERS[DEFAULT_PROVIDER]


def test_get_provider_unknown_raises():
    with pytest.raises(ValueError):
        get_provider("nonexistent-provider")


def test_ninerouter_gemini_provider_delegates(monkeypatch):
    calls = []

    def fake_synthesize(text, voice, style, language):
        calls.append((text, voice, style, language))
        return b"RIFFfakewav", "gemini-3.1-flash-tts-preview"

    monkeypatch.setattr(ai_video_tts, "synthesize", fake_synthesize)
    provider = NineRouterGeminiProvider()
    wav, model = provider.synthesize("Hello world.", "Iapetus", "Natural", "English")

    assert wav == b"RIFFfakewav"
    assert model == "gemini-3.1-flash-tts-preview"
    assert calls == [("Hello world.", "Iapetus", "Natural", "English")]
