from types import SimpleNamespace

import openai

from app.services import ai_caption, news_copywriter, nine_router


def _install_fake_openai(monkeypatch):
    calls: list[dict] = []

    class FakeCompletions:
        def create(self, **kw):
            calls.append(kw)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
            )

    class FakeOpenAI:
        def __init__(self, **kw):
            self.init_kwargs = kw
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(
        nine_router,
        "get_nine_router_config",
        lambda: SimpleNamespace(
            base_url="http://x/v1",
            api_key="k",
            model="m",
            discussion_model=None,
        ),
    )
    return calls


def test_call_router_bypass_header(monkeypatch):
    calls = _install_fake_openai(monkeypatch)

    assert ai_caption._call_router("p") == "ok"
    assert "extra_headers" not in calls[-1]

    assert ai_caption._call_router("p", bypass_agy=True) == "ok"
    assert calls[-1]["extra_headers"] == {"X-Agy-Bypass": "1"}


def test_call_router_model_and_generate_caption_pass_bypass(monkeypatch):
    calls = _install_fake_openai(monkeypatch)

    assert ai_caption.call_router_model("p", "m2", bypass_agy=True) == "ok"
    assert calls[-1]["extra_headers"] == {"X-Agy-Bypass": "1"}

    text, provider = ai_caption.generate_caption("p", force_provider="router", bypass_agy=True)
    assert (text, provider) == ("ok", "router")
    assert calls[-1]["extra_headers"] == {"X-Agy-Bypass": "1"}


def test_news_copywriter_generate_with_fallback_passes_bypass(monkeypatch):
    recorded: list[tuple[tuple, dict]] = []

    def fake_generate_caption(*args, **kwargs):
        recorded.append((args, kwargs))
        return ('{"x":1}', "9router")

    monkeypatch.setattr(news_copywriter, "generate_caption", fake_generate_caption)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", lambda **kw: None)

    result, provider = news_copywriter._generate_with_fallback(
        "prompt",
        lambda raw: raw,
        context="news_copy",
    )
    assert result == '{"x":1}'
    assert provider == "9router"
    assert len(recorded) == 1
    assert recorded[0][1]["bypass_agy"] is True
