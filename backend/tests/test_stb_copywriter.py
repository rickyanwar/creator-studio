"""Tests for opt-in Mode 2 STB copywriter routing, telemetry, DB tx release, and fallbacks."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import DefaultClause, JSON, create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.news_sources import NewsSource
from app.models.scraped_articles import ScrapedArticle
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services import gptcli_client, news_copywriter, stb_copywriter
from app.services.gptcli_client import GptcliTextEndpoint
from app.services.prompt_polish import PolishUnavailable
from app.services.stb_copywriter import StbCopywriterUnavailable


def _stb_error(kind: str, detail: str = "sensitive internal upstream detail") -> StbCopywriterUnavailable:
    try:
        return StbCopywriterUnavailable(kind, detail)
    except TypeError:
        return StbCopywriterUnavailable(kind)


def _make_fanpage(**kwargs):
    defaults = {
        "id": 11,
        "name": "MotoGP Hub",
        "mode2_title_max_chars": 80,
        "mode2_source_attribution": True,
        "mode2_caption_language": "en",
        "mode2_caption_tone": "informative",
        "mode2_caption_max_length": 500,
        "mode2_caption_hashtag_count": 5,
        "mode2_caption_cta_text": "",
        "mode2_caption_custom_prompt": "",
        "mode2_gallery_niches": ["MotoGP"],
        "quote_shorten_enabled": False,
        "default_news_template_id": None,
        "default_quote_template_id": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _make_article(**kwargs):
    defaults = {
        "id": 42,
        "scraped_title": "Marc Marquez dominates Aragon qualifying",
        "scraped_content": "Marc Marquez set the fastest lap in Aragon qualifying.",
        "news_source": SimpleNamespace(
            name="Crash.net",
            caption_language=None,
            caption_tone=None,
            caption_max_length=None,
            caption_hashtag_count=None,
            caption_cta_text=None,
            caption_custom_prompt=None,
        ),
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


@pytest.fixture
def sqlite_session():
    tables = (
        TargetFanpage.__table__,
        NewsSource.__table__,
        ScrapedArticle.__table__,
    )
    saved_cols = []
    for tbl in tables:
        for col in tbl.columns:
            if isinstance(col.type, ARRAY):
                saved_cols.append((col, col.type, col.server_default))
                col.type = JSON()
                col.server_default = DefaultClause("[]") if not col.nullable else None
            elif isinstance(col.type, JSONB):
                saved_cols.append((col, col.type, col.server_default))
                col.type = JSON()

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in tables:
        tbl.create(bind=engine, checkfirst=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()
        for col, orig_type, orig_default in saved_cols:
            col.type = orig_type
            col.server_default = orig_default


def test_stb_opt_in_only_skips_when_unconfigured(monkeypatch):
    fp = _make_fanpage()
    art = _make_article()
    get_ep = MagicMock(return_value=None)
    gen_stb = MagicMock()
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router caption"), "router"))
    events = MagicMock()

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", get_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None,
    )

    assert parsed[2] == "Router title"
    assert provider == "router"
    get_ep.assert_called_once_with()
    gen_stb.assert_not_called()
    events.assert_not_called()
    router.assert_called_once()


@pytest.mark.parametrize("context", ["pro_poster_brief", "discussion_copy"])
def test_stb_skipped_for_non_mode2_contexts(monkeypatch, context):
    fp = _make_fanpage()
    art = _make_article()
    get_ep = MagicMock(return_value=SimpleNamespace(url="http://stb.local/v1/chat/completions"))
    gen_stb = MagicMock()
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router caption"), "router"))
    events = MagicMock()

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", get_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context=context,
        endpoint=None, thread=None,
    )

    assert provider == "router"
    assert parsed[2] == "Router title"
    get_ep.assert_not_called()
    gen_stb.assert_not_called()
    events.assert_not_called()


@pytest.mark.parametrize("forced", ["router", "gemini", "groq"])
def test_stb_skipped_when_force_provider_set(monkeypatch, forced):
    fp = _make_fanpage()
    art = _make_article()
    get_ep = MagicMock(return_value=SimpleNamespace(url="http://stb.local/v1/chat/completions"))
    gen_stb = MagicMock()
    router = MagicMock(return_value=(("news", False, "Forced title", "", "Forced caption"), forced))
    events = MagicMock()

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", get_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", forced, fanpage=fp, article=art, context="news_copy",
        endpoint=GptcliTextEndpoint("http://localhost:8101", "test"), thread="news-copy-motogp",
    )

    assert provider == forced
    assert parsed[2] == "Forced title"
    get_ep.assert_not_called()
    gen_stb.assert_not_called()
    events.assert_not_called()
    assert router.call_args.args[2] == forced


def test_generate_news_copy_normal_entrypoint_uses_stb_and_preserves_legacy_enum(monkeypatch):
    fp = _make_fanpage()
    art = _make_article()
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")
    stb_reply = (
        '{"type":"news","is_breaking":true,'
        '"title":"Marquez takes **Aragon pole**","subtitle":"Qualifying",'
        '"caption":"Marc Marquez grabbed pole position at Aragon."}'
    )
    gen_stb = MagicMock(return_value=stb_reply)
    chatgpt = MagicMock()
    router = MagicMock()
    events = MagicMock()

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)
    monkeypatch.setattr(gptcli_client, "generate_text", chatgpt)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", return_value=None):
        res = news_copywriter.generate_news_copy(fp, art)

    assert res.category == "news"
    assert res.is_breaking is True
    assert res.title == "Marquez takes **Aragon pole**"
    assert res.subtitle == "Qualifying"
    assert res.caption == "Marc Marquez grabbed pole position at Aragon."
    assert res.provider is None  # preserves PublishJob.ai_provider_used legacy enum

    gen_stb.assert_called_once()
    assert gen_stb.call_args.args[0] is stb_ep
    assert "Marc Marquez dominates Aragon qualifying" in gen_stb.call_args.args[1]
    chatgpt.assert_not_called()
    router.assert_not_called()

    events.assert_called_once()
    kwargs = events.call_args.kwargs
    assert kwargs["context"] == "news_copy_stb"
    assert kwargs["fanpage_id"] == fp.id
    assert kwargs["article_id"] == art.id
    assert kwargs["outcome"] == "success"
    assert kwargs["models_tried"] == ["stb:auto"]
    assert kwargs["final_provider"] == "stb"
    assert kwargs["error_message"] is None
    assert isinstance(kwargs["latency_ms"], int) and kwargs["latency_ms"] >= 0


def test_generate_news_copy_stb_preserves_quote_cleanup_and_title_retry(monkeypatch):
    fp = _make_fanpage()
    art = _make_article()
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")
    events = MagicMock()

    # 1) Quote cleanup & caption sync
    quote_reply = (
        '{"type":"quote","is_breaking":false,'
        '"title":"We had zero grip from lap one",'
        '"subtitle":"Marc Marquez, World Champion",'
        '"caption":"Tough race day.\\n\\n🗣️ \\"Old translated quote\\"\\n\\n#MotoGP"}'
    )
    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", MagicMock(return_value=quote_reply))
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", return_value=None):
        quote_res = news_copywriter.generate_news_copy(fp, art)

    assert quote_res.category == "quote"
    assert quote_res.subtitle == "Marc Marquez"
    assert '🗣️ "We had zero grip from lap one"' in quote_res.caption
    assert quote_res.provider is None

    # 2) Title over fit budget triggers news_copy_retry through STB
    events.reset_mock()
    long_title = "Marc Marquez secures sensational and dominant **Aragon Grand Prix pole**"
    short_title = "Marquez storms to **Aragon pole**"
    first = (
        f'{{"type":"news","is_breaking":false,"title":"{long_title}",'
        '"subtitle":"First sub","caption":"First caption"}'
    )
    second = (
        f'{{"type":"news","is_breaking":false,"title":"{short_title}",'
        '"subtitle":"Second sub","caption":"Second caption"}'
    )
    gen_stb = MagicMock(side_effect=[first, second])
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", side_effect=lambda db, f, cat: 45 if cat == "news" else None):
        retry_res = news_copywriter.generate_news_copy(fp, art)

    assert gen_stb.call_count == 2
    assert "rewrite ONLY the title to at most 45 characters" in gen_stb.call_args_list[1].args[1]
    assert retry_res.title == short_title
    assert retry_res.subtitle == "First sub"
    assert retry_res.caption == "First caption"
    assert retry_res.provider is None
    assert [c.kwargs["context"] for c in events.call_args_list] == ["news_copy_stb", "news_copy_retry_stb"]
    assert all(c.kwargs["final_provider"] == "stb" for c in events.call_args_list)


def test_stb_uses_custom_parser_and_falls_back_on_custom_parse_error(monkeypatch):
    fp = _make_fanpage()
    art = _make_article()
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")
    events = MagicMock()
    router = MagicMock(return_value=("router-parsed", "router"))

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)

    def custom_parser(raw: str):
        if raw == "GOOD":
            return {"custom": raw}
        raise ValueError("bad custom format")

    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", lambda ep, p: "GOOD")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None, parse_fn=custom_parser, invalid_output_reason="invalid_custom_copy",
    )
    assert parsed == {"custom": "GOOD"}
    assert provider is None
    router.assert_not_called()

    events.reset_mock()
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", lambda ep, p: "BAD_RAW_SECRET")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None, parse_fn=custom_parser, invalid_output_reason="invalid_custom_copy",
    )
    assert parsed == "router-parsed"
    assert provider == "router"
    assert events.call_args.kwargs["outcome"] == "fallback"
    assert events.call_args.kwargs["error_message"] == "invalid_custom_copy"
    assert "BAD_RAW_SECRET" not in events.call_args.kwargs["error_message"]
    assert router.call_args.args[1] is custom_parser


def test_stb_releases_read_tx_before_network_io(sqlite_session, monkeypatch):
    fp = TargetFanpage(
        name="F1 News",
        is_active=True,
        mode2_publish_mode=PublishMode.manual_review,
        mode2_gallery_niches=["F1"],
    )
    ns = NewsSource(name="Motorsport", category_url="https://example.com/feed")
    sqlite_session.add_all([fp, ns])
    sqlite_session.flush()
    art = ScrapedArticle(
        news_source_id=ns.id,
        article_url="https://example.com/story-stb-1",
        scraped_title="Driver wins race",
        scraped_content="Full story text",
    )
    sqlite_session.add(art)
    sqlite_session.commit()

    loaded_fp = sqlite_session.query(TargetFanpage).filter_by(id=fp.id).first()
    loaded_art = sqlite_session.query(ScrapedArticle).filter_by(id=art.id).first()
    assert sqlite_session.in_transaction() is True

    seen_tx = []
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")

    def fake_stb(*args, **kwargs):
        seen_tx.append(("stb", sqlite_session.in_transaction()))
        raise _stb_error("busy")

    def fake_chatgpt(*args, **kwargs):
        seen_tx.append(("gptcli", sqlite_session.in_transaction()))
        raise PolishUnavailable("chatgpt_busy", "busy")

    def fake_generate_caption(*args, **kwargs):
        seen_tx.append(("router", sqlite_session.in_transaction()))
        return ('{"type":"news","is_breaking":false,"title":"Title","subtitle":"Sub","caption":"Caption"}', "router")

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", fake_stb)
    monkeypatch.setattr(gptcli_client, "generate_text", fake_chatgpt)
    monkeypatch.setattr(news_copywriter, "generate_caption", fake_generate_caption)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", lambda **kwargs: None)
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(discussion_model="FlashFast"),
    )

    endpoint = GptcliTextEndpoint("http://localhost:8101", "tok", "kedua")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=loaded_fp, article=loaded_art,
        context="news_copy", endpoint=endpoint, thread="news-copy-f1",
    )

    assert parsed[2] == "Title"
    assert provider == "router"
    assert seen_tx == [("stb", False), ("gptcli", False), ("router", False)]
    assert loaded_fp.name == "F1 News"
    assert loaded_art.scraped_title == "Driver wins race"


@pytest.mark.parametrize("kind", ["busy", "unavailable", "timeout", "malformed_response"])
def test_stb_failure_falls_back_to_gptcli_then_router_preserving_precedence(monkeypatch, kind):
    fp = _make_fanpage()
    art = _make_article()
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")
    gptcli_ep = GptcliTextEndpoint("http://localhost:8101", "test", "kedua")

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(
        stb_copywriter,
        "generate_stb_copy",
        MagicMock(side_effect=_stb_error(kind, "secret-token-or-html-dump")),
    )

    # 1) gptcli configured and succeeds before router
    chatgpt = MagicMock(return_value=SimpleNamespace(text='{"title":"GPTCLI title","caption":"GPTCLI cap"}'))
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router cap"), "router"))
    events = MagicMock()
    monkeypatch.setattr(gptcli_client, "generate_text", chatgpt)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=gptcli_ep, thread="news-copy-motogp",
    )

    assert parsed[2] == "GPTCLI title"
    assert provider is None
    chatgpt.assert_called_once()
    router.assert_not_called()
    assert [c.kwargs["context"] for c in events.call_args_list] == ["news_copy_stb", "news_copy_chatgpt"]
    stb_event = events.call_args_list[0].kwargs
    assert stb_event["outcome"] == "fallback"
    assert stb_event["models_tried"] == ["stb:auto"]
    assert stb_event["final_provider"] is None
    assert stb_event["error_message"] == kind
    assert "secret-token-or-html-dump" not in stb_event["error_message"]

    # 2) gptcli also unavailable -> falls through to router
    events.reset_mock()
    chatgpt.side_effect = PolishUnavailable("chatgpt_busy", "busy")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=gptcli_ep, thread="news-copy-motogp",
    )
    assert parsed[2] == "Router title"
    assert provider == "router"
    router.assert_called_once()


@pytest.mark.parametrize("bad_reply", [
    "not json at all secret_leak",
    '{"type":"news","title":"","caption":"missing title"}',
    '{"type":"news","title":"missing caption","caption":""}',
])
def test_stb_invalid_parsed_copy_logs_sanitized_reason_and_falls_back(monkeypatch, bad_reply):
    fp = _make_fanpage()
    art = _make_article()
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router cap"), "router"))
    events = MagicMock()

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", MagicMock(return_value=bad_reply))
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None,
    )

    assert parsed[2] == "Router title"
    assert provider == "router"
    router.assert_called_once()
    events.assert_called_once()
    kwargs = events.call_args.kwargs
    assert kwargs["context"] == "news_copy_stb"
    assert kwargs["outcome"] == "fallback"
    assert kwargs["models_tried"] == ["stb:auto"]
    assert kwargs["final_provider"] is None
    assert kwargs["error_message"] == "invalid_news_copy"


def test_stb_misconfigured_endpoint_logs_sanitized_reason_and_falls_back(monkeypatch):
    fp = _make_fanpage()
    art = _make_article()
    gen_stb = MagicMock()
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router cap"), "router"))
    events = MagicMock()

    monkeypatch.setattr(
        stb_copywriter,
        "get_stb_copywriter_endpoint",
        MagicMock(side_effect=_stb_error("invalid_url", "https://user:pass@bad")),
    )
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None,
    )

    assert parsed[2] == "Router title"
    assert provider == "router"
    gen_stb.assert_not_called()
    router.assert_called_once()
    events.assert_called_once()
    kwargs = events.call_args.kwargs
    assert kwargs["context"] == "news_copy_stb"
    assert kwargs["outcome"] == "fallback"
    assert kwargs["models_tried"] == ["stb:auto"]
    assert kwargs["final_provider"] is None
    assert kwargs["error_message"] == "invalid_url"
    assert "user:pass" not in kwargs["error_message"]


@pytest.mark.parametrize(
    ("bad_url", "bad_key", "expected_kind", "forbidden_fragment"),
    [
        ("http://☃.com", "ascii-secret-key", "invalid_url", "☃"),
        ("https://stb.internal/v1", "tést-secret-☃", "invalid_credentials", "tést"),
    ],
)
def test_stb_static_misconfigurations_log_fallback_and_reach_router(
    monkeypatch, bad_url, bad_key, expected_kind, forbidden_fragment,
):
    from app.config import get_settings

    fp = _make_fanpage()
    art = _make_article()
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router cap"), "router"))
    events = MagicMock()

    monkeypatch.setenv("STB_COPYWRITER_BASE_URL", bad_url)
    monkeypatch.setenv("STB_COPYWRITER_API_KEY", bad_key)
    get_settings.cache_clear()
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    try:
        parsed, provider = news_copywriter._generate_news_with_fallback(
            "prompt", None, fanpage=fp, article=art, context="news_copy",
            endpoint=None, thread=None,
        )
    finally:
        get_settings.cache_clear()

    assert parsed[2] == "Router title"
    assert provider == "router"
    router.assert_called_once()
    events.assert_called_once()
    kwargs = events.call_args.kwargs
    assert kwargs["context"] == "news_copy_stb"
    assert kwargs["outcome"] == "fallback"
    assert kwargs["final_provider"] is None
    assert kwargs["error_message"] == expected_kind
    assert forbidden_fragment not in kwargs["error_message"]
    assert bad_key not in kwargs["error_message"]
