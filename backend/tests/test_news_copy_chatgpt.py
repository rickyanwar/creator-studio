from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import gptcli_client, news_copywriter
from app.services.gptcli_client import GptcliTextEndpoint
from app.services.prompt_polish import PolishUnavailable


@pytest.mark.parametrize(("niches", "thread"), [
    (["MotoGP"], "news-copy-motogp"),
    (["F1", "Formula 1"], "news-copy-f1"),
    (["NFL"], "news-copy-nfl"),
    (["F1", "MotoGP"], None),
    ([], None),
])
def test_news_copy_resolves_one_niche(niches, thread):
    assert news_copywriter.news_copy_thread(SimpleNamespace(mode2_gallery_niches=niches)) == thread


def test_news_copy_chatgpt_uses_only_its_niche_and_keeps_router_fallback(monkeypatch):
    profile = SimpleNamespace(id=3)
    article = SimpleNamespace(id=7)
    endpoint = GptcliTextEndpoint("http://localhost:8101", "test")
    valid = '{"title":"New headline","caption":"New caption"}'
    chatgpt = Mock(return_value=SimpleNamespace(text=valid))
    router = Mock(return_value=(("news", False, "Router headline", "", "Router caption"), "router"))
    monkeypatch.setattr(gptcli_client, "generate_text", chatgpt)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    events = Mock()
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    def generate(force=None):
        return news_copywriter._generate_news_with_fallback(
            "article prompt", force, fanpage=profile, article=article,
            context="news_copy", endpoint=endpoint, thread="news-copy-nfl",
        )

    parsed, provider = generate()
    assert parsed[2] == "New headline"
    assert provider is None
    router.assert_not_called()
    assert chatgpt.call_args.kwargs["news_thread"] == "news-copy-nfl"
    assert events.call_args.kwargs["final_provider"] == "gptcli"

    chatgpt.side_effect = PolishUnavailable("chatgpt_busy", "account busy")
    assert generate()[1] == "router"
    assert events.call_args.kwargs["outcome"] == "failed"
    chatgpt.reset_mock()
    assert generate("router")[1] == "router"
    chatgpt.assert_not_called()
