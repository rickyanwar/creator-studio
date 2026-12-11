"""Tests for opt-in Mode 2 STB copywriter routing, telemetry, DB tx release, and fallbacks."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest
from sqlalchemy import DefaultClause, JSON, create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.ai_copy_events import AICopyEvent
from app.models.news_sources import NewsSource
from app.models.scraped_articles import ScrapedArticle
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services import ai_caption, gptcli_client, news_copywriter, nine_router, stb_copywriter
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


def _news_json(title: str, caption: str = "Caption", subtitle: str = "Sub") -> str:
    return f'{{"type":"news","is_breaking":false,"title":"{title}","subtitle":"{subtitle}","caption":"{caption}"}}'


def _mock_agy_gateway(
    monkeypatch,
    *,
    base_url: str = "http://172.17.0.1:8097/v1",
    api_key: str = "gw-secret",
    model: str = "FlashFast",
    status_handler=None,
    openai_factory=None,
):
    monkeypatch.setattr(
        nine_router,
        "get_nine_router_config",
        lambda: SimpleNamespace(
            enabled=True,
            base_url=base_url,
            api_key=api_key,
            model=model,
            discussion_model=model,
        ),
    )
    if status_handler is not None:
        real_client = httpx.Client
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(status_handler), **kw),
        )
    if openai_factory is not None:
        monkeypatch.setattr(openai, "OpenAI", openai_factory)


@pytest.fixture
def pilot_env(monkeypatch):
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")
    get_ep = MagicMock(return_value=stb_ep)
    gen_stb = MagicMock(return_value=_news_json("STB title", "STB cap"))
    codex = MagicMock(return_value=_news_json("Codex title", "Codex cap"))
    agy = MagicMock(return_value=_news_json("AGY title", "AGY cap"))
    chatgpt = MagicMock()
    router = MagicMock(return_value=(("news", False, "Router title", "", "Router cap"), "router"))
    events = MagicMock()

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", get_ep)
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", gen_stb)
    monkeypatch.setattr(ai_caption, "call_router_model", codex)
    monkeypatch.setattr(ai_caption, "call_agy_only", agy)
    monkeypatch.setattr(gptcli_client, "generate_text", chatgpt)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    return SimpleNamespace(
        fp=_make_fanpage(),
        art=_make_article(),
        stb_ep=stb_ep,
        gptcli_ep=GptcliTextEndpoint("http://localhost:8101", "test", "kedua"),
        get_ep=get_ep,
        gen_stb=gen_stb,
        codex=codex,
        agy=agy,
        chatgpt=chatgpt,
        router=router,
        events=events,
    )


@pytest.fixture
def sqlite_session():
    tables = (
        TargetFanpage.__table__,
        NewsSource.__table__,
        ScrapedArticle.__table__,
        AICopyEvent.__table__,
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


def test_stb_opt_out_preserves_gptcli_then_legacy_router_without_codex_or_agy(pilot_env):
    pilot_env.get_ep.return_value = None

    # 1) No gptcli -> legacy router directly
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=None, thread=None,
    )
    assert (parsed[2], provider) == ("Router title", "router")
    pilot_env.get_ep.assert_called_once_with()
    pilot_env.gen_stb.assert_not_called()
    pilot_env.codex.assert_not_called()
    pilot_env.agy.assert_not_called()
    pilot_env.events.assert_not_called()

    # 2) gptcli configured -> gptcli succeeds before legacy router
    pilot_env.router.reset_mock()
    pilot_env.chatgpt.return_value = SimpleNamespace(text='{"title":"GPTCLI title","caption":"GPTCLI cap"}')
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )
    assert (parsed[2], provider) == ("GPTCLI title", None)
    pilot_env.chatgpt.assert_called_once()
    pilot_env.router.assert_not_called()
    pilot_env.codex.assert_not_called()
    pilot_env.agy.assert_not_called()

    # 3) gptcli fails -> falls back to legacy router (not pilot chain)
    pilot_env.chatgpt.side_effect = PolishUnavailable("chatgpt_busy", "busy")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )
    assert (parsed[2], provider) == ("Router title", "router")
    pilot_env.router.assert_called_once()
    pilot_env.codex.assert_not_called()
    pilot_env.agy.assert_not_called()


@pytest.mark.parametrize("context", ["pro_poster_brief", "discussion_copy"])
def test_stb_skipped_for_non_mode2_contexts(pilot_env, context):
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context=context,
        endpoint=None, thread=None,
    )
    assert (parsed[2], provider) == ("Router title", "router")
    pilot_env.get_ep.assert_not_called()
    pilot_env.gen_stb.assert_not_called()
    pilot_env.codex.assert_not_called()
    pilot_env.agy.assert_not_called()
    pilot_env.events.assert_not_called()


@pytest.mark.parametrize("forced", ["router", "gemini", "groq"])
def test_stb_skipped_when_force_provider_set(pilot_env, forced):
    pilot_env.router.return_value = (("news", False, "Forced title", "", "Forced caption"), forced)
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", forced, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )
    assert (parsed[2], provider) == ("Forced title", forced)
    pilot_env.get_ep.assert_not_called()
    pilot_env.gen_stb.assert_not_called()
    pilot_env.codex.assert_not_called()
    pilot_env.agy.assert_not_called()
    pilot_env.events.assert_not_called()
    assert pilot_env.router.call_args.args[2] == forced


def test_generate_news_copy_normal_entrypoint_uses_stb_and_preserves_legacy_enum(pilot_env, monkeypatch):
    pilot_env.gen_stb.return_value = (
        '{"type":"news","is_breaking":true,'
        '"title":"Marquez takes **Aragon pole**","subtitle":"Qualifying",'
        '"caption":"Marc Marquez grabbed pole position at Aragon."}'
    )
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", return_value=None):
        res = news_copywriter.generate_news_copy(pilot_env.fp, pilot_env.art)

    assert res.category == "news"
    assert res.is_breaking is True
    assert res.title == "Marquez takes **Aragon pole**"
    assert res.subtitle == "Qualifying"
    assert res.caption == "Marc Marquez grabbed pole position at Aragon."
    assert res.provider is None

    pilot_env.gen_stb.assert_called_once()
    assert pilot_env.gen_stb.call_args.args[0] is pilot_env.stb_ep
    assert "Marc Marquez dominates Aragon qualifying" in pilot_env.gen_stb.call_args.args[1]
    for mock_obj in (pilot_env.codex, pilot_env.agy, pilot_env.chatgpt, pilot_env.router):
        mock_obj.assert_not_called()

    pilot_env.events.assert_called_once()
    kwargs = pilot_env.events.call_args.kwargs
    assert kwargs["context"] == "news_copy_stb"
    assert kwargs["fanpage_id"] == pilot_env.fp.id
    assert kwargs["article_id"] == pilot_env.art.id
    assert kwargs["outcome"] == "success"
    assert kwargs["models_tried"] == ["stb:auto"]
    assert kwargs["final_provider"] == "stb"
    assert kwargs["error_message"] is None
    assert isinstance(kwargs["latency_ms"], int) and kwargs["latency_ms"] >= 0


def test_generate_news_copy_stb_preserves_quote_cleanup_and_title_retry(pilot_env, monkeypatch):
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)

    # 1) Quote cleanup & caption sync
    pilot_env.gen_stb.return_value = (
        '{"type":"quote","is_breaking":false,'
        '"title":"We had zero grip from lap one",'
        '"subtitle":"Marc Marquez, World Champion",'
        '"caption":"Tough race day.\\n\\n🗣️ \\"Old translated quote\\"\\n\\n#MotoGP"}'
    )
    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", return_value=None):
        quote_res = news_copywriter.generate_news_copy(pilot_env.fp, pilot_env.art)

    assert quote_res.category == "quote"
    assert quote_res.subtitle == "Marc Marquez"
    assert '🗣️ "We had zero grip from lap one"' in quote_res.caption
    assert quote_res.provider is None

    # 2) Title over fit budget triggers news_copy_retry through STB
    pilot_env.events.reset_mock()
    pilot_env.gen_stb.reset_mock()
    long_title = "Marc Marquez secures sensational and dominant **Aragon Grand Prix pole**"
    short_title = "Marquez storms to **Aragon pole**"
    pilot_env.gen_stb.side_effect = [
        _news_json(long_title, "First caption", "First sub"),
        _news_json(short_title, "Second caption", "Second sub"),
    ]

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", side_effect=lambda db, f, cat: 45 if cat == "news" else None):
        retry_res = news_copywriter.generate_news_copy(pilot_env.fp, pilot_env.art)

    assert pilot_env.gen_stb.call_count == 2
    assert "rewrite ONLY the title to at most 45 characters" in pilot_env.gen_stb.call_args_list[1].args[1]
    assert (retry_res.title, retry_res.subtitle, retry_res.caption, retry_res.provider) == (
        short_title, "First sub", "First caption", None
    )
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb", "news_copy_retry_stb"]
    assert all(c.kwargs["final_provider"] == "stb" for c in pilot_env.events.call_args_list)


def test_stb_uses_custom_parser_and_falls_back_through_codex_then_agy(pilot_env):
    def custom_parser(raw: str):
        if raw.startswith("GOOD"):
            return {"custom": raw}
        raise ValueError("bad custom format")

    pilot_env.codex.return_value = "GOOD_CODEX"
    pilot_env.agy.return_value = "GOOD_AGY"
    pilot_env.gen_stb.return_value = "GOOD_STB"

    # 1) STB succeeds -> short-circuits before Codex/AGY
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=None, thread=None, parse_fn=custom_parser, invalid_output_reason="invalid_custom_copy",
    )
    assert (parsed, provider) == ({"custom": "GOOD_STB"}, None)
    pilot_env.codex.assert_not_called()
    pilot_env.agy.assert_not_called()
    pilot_env.router.assert_not_called()

    # 2) STB fails custom_parser -> Codex succeeds with same custom_parser
    pilot_env.events.reset_mock()
    pilot_env.gen_stb.return_value = "BAD_RAW_SECRET"
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
        parse_fn=custom_parser, invalid_output_reason="invalid_custom_copy",
    )
    assert (parsed, provider) == ({"custom": "GOOD_CODEX"}, "router")
    pilot_env.codex.assert_called_once_with("prompt", nine_router.CODEX_FALLBACK_MODEL, bypass_agy=True)
    pilot_env.agy.assert_not_called()
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb", "news_copy"]
    assert pilot_env.events.call_args_list[0].kwargs["error_message"] == "invalid_custom_copy"
    assert "BAD_RAW_SECRET" not in pilot_env.events.call_args_list[0].kwargs["error_message"]
    assert pilot_env.events.call_args_list[1].kwargs["final_provider"] == "codex"

    # 3) STB + Codex fail custom_parser -> AGY recovers with same custom_parser
    pilot_env.events.reset_mock()
    pilot_env.codex.reset_mock()
    pilot_env.codex.return_value = "BAD_CODEX_RAW_SECRET"
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
        parse_fn=custom_parser, invalid_output_reason="invalid_custom_copy",
    )
    assert (parsed, provider) == ({"custom": "GOOD_AGY"}, "router")
    pilot_env.codex.assert_called_once_with("prompt", nine_router.CODEX_FALLBACK_MODEL, bypass_agy=True)
    pilot_env.agy.assert_called_once_with("prompt")
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()
    assert pilot_env.events.call_args_list[1].kwargs["outcome"] == "recovered"
    assert pilot_env.events.call_args_list[1].kwargs["final_provider"] == "agy"
    assert pilot_env.events.call_args_list[1].kwargs["models_tried"] == [nine_router.CODEX_FALLBACK_MODEL, "agy"]
    assert pilot_env.events.call_args_list[1].kwargs["error_message"] == "invalid_custom_copy"
    assert "BAD_CODEX_RAW_SECRET" not in pilot_env.events.call_args_list[1].kwargs["error_message"]


@pytest.mark.parametrize("misconfigured", [False, True])
def test_stb_releases_read_tx_before_network_io(sqlite_session, pilot_env, misconfigured):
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

    def fake_stb(*args, **kwargs):
        seen_tx.append(("stb", sqlite_session.in_transaction()))
        raise _stb_error("busy")

    def fake_codex(prompt, model, *, bypass_agy=False):
        seen_tx.append(("codex", sqlite_session.in_transaction()))
        raise TimeoutError("codex timeout")

    def fake_agy(prompt):
        seen_tx.append(("agy", sqlite_session.in_transaction()))
        return _news_json("Title")

    if misconfigured:
        pilot_env.get_ep.side_effect = _stb_error("invalid_url", "https://user:pass@bad")
    pilot_env.gen_stb.side_effect = fake_stb
    pilot_env.codex.side_effect = fake_codex
    pilot_env.agy.side_effect = fake_agy

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=loaded_fp, article=loaded_art,
        context="news_copy", endpoint=pilot_env.gptcli_ep, thread="news-copy-f1",
    )

    assert (parsed[2], provider) == ("Title", "router")
    expected_tx = [("codex", False), ("agy", False)] if misconfigured else [("stb", False), ("codex", False), ("agy", False)]
    assert seen_tx == expected_tx
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()
    assert loaded_fp.name == "F1 News"
    assert loaded_art.scraped_title == "Driver wins race"


@pytest.mark.parametrize(
    ("stb_effect", "expected_stb_reason"),
    [
        (_stb_error("busy", "secret-token-or-html-dump"), "busy"),
        (_stb_error("unavailable", "secret-token-or-html-dump"), "unavailable"),
        (_stb_error("timeout", "secret-token-or-html-dump"), "timeout"),
        (_stb_error("malformed_response", "secret-token-or-html-dump"), "malformed_response"),
        ("not json at all secret-token-or-html-dump", "invalid_news_copy"),
        ('{"type":"news","title":"","caption":"missing title"}', "invalid_news_copy"),
        ('{"type":"news","title":"missing caption","caption":""}', "invalid_news_copy"),
    ],
)
def test_stb_failure_or_invalid_output_routes_to_codex_then_agy(pilot_env, stb_effect, expected_stb_reason):
    if isinstance(stb_effect, Exception):
        pilot_env.gen_stb.side_effect = stb_effect
    else:
        pilot_env.gen_stb.return_value = stb_effect

    # 1) Codex succeeds -> short-circuits before AGY, never touches gptcli or legacy router
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )
    assert (parsed[2], provider) == ("Codex title", "router")
    pilot_env.codex.assert_called_once_with("prompt", nine_router.CODEX_FALLBACK_MODEL, bypass_agy=True)
    pilot_env.agy.assert_not_called()
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb", "news_copy"]
    stb_event = pilot_env.events.call_args_list[0].kwargs
    assert stb_event["outcome"] == "fallback"
    assert stb_event["models_tried"] == ["stb:auto"]
    assert stb_event["final_provider"] is None
    assert stb_event["error_message"] == expected_stb_reason
    assert "secret-token-or-html-dump" not in stb_event["error_message"]
    codex_event = pilot_env.events.call_args_list[1].kwargs
    assert codex_event["outcome"] == "success"
    assert codex_event["models_tried"] == [nine_router.CODEX_FALLBACK_MODEL]
    assert codex_event["final_provider"] == "codex"
    assert codex_event["error_message"] is None

    # 2) Codex fails transport -> triggers ONE AGY attempt and recovers
    pilot_env.events.reset_mock()
    pilot_env.codex.reset_mock()
    pilot_env.codex.side_effect = TimeoutError("codex secret leak timeout")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )
    assert (parsed[2], provider) == ("AGY title", "router")
    pilot_env.codex.assert_called_once_with("prompt", nine_router.CODEX_FALLBACK_MODEL, bypass_agy=True)
    pilot_env.agy.assert_called_once_with("prompt")
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()
    agy_event = pilot_env.events.call_args_list[1].kwargs
    assert agy_event["outcome"] == "recovered"
    assert agy_event["models_tried"] == [nine_router.CODEX_FALLBACK_MODEL, "agy"]
    assert agy_event["final_provider"] == "agy"
    assert agy_event["error_message"] == "codex_timeout"
    assert "secret leak" not in agy_event["error_message"]


@pytest.mark.parametrize(
    ("bad_url", "bad_key", "expected_kind", "forbidden_fragment"),
    [
        (None, None, "invalid_url", "user:pass"),
        ("http://☃.com", "ascii-secret-key", "invalid_url", "☃"),
        ("https://stb.internal/v1", "tést-secret-☃", "invalid_credentials", "tést"),
    ],
)
def test_stb_misconfigurations_log_sanitized_reason_and_reach_pilot_chain(
    monkeypatch, pilot_env, bad_url, bad_key, expected_kind, forbidden_fragment,
):
    from app.config import get_settings

    if bad_url is None:
        pilot_env.get_ep.side_effect = _stb_error("invalid_url", "https://user:pass@bad")
    else:
        monkeypatch.undo()
        # Re-apply mocks around real get_stb_copywriter_endpoint
        monkeypatch.setattr(stb_copywriter, "generate_stb_copy", pilot_env.gen_stb)
        monkeypatch.setattr(ai_caption, "call_router_model", pilot_env.codex)
        monkeypatch.setattr(ai_caption, "call_agy_only", pilot_env.agy)
        monkeypatch.setattr(gptcli_client, "generate_text", pilot_env.chatgpt)
        monkeypatch.setattr(news_copywriter, "_generate_with_fallback", pilot_env.router)
        monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", pilot_env.events)
        monkeypatch.setenv("STB_COPYWRITER_BASE_URL", bad_url)
        monkeypatch.setenv("STB_COPYWRITER_API_KEY", bad_key)
        get_settings.cache_clear()

    try:
        parsed, provider = news_copywriter._generate_news_with_fallback(
            "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
            endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
        )
    finally:
        get_settings.cache_clear()

    assert (parsed[2], provider) == ("Codex title", "router")
    pilot_env.gen_stb.assert_not_called()
    pilot_env.codex.assert_called_once()
    pilot_env.agy.assert_not_called()
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb", "news_copy"]
    stb_kwargs = pilot_env.events.call_args_list[0].kwargs
    assert stb_kwargs["outcome"] == "fallback"
    assert stb_kwargs["models_tried"] == ["stb:auto"]
    assert stb_kwargs["final_provider"] is None
    assert stb_kwargs["error_message"] == expected_kind
    assert forbidden_fragment not in stb_kwargs["error_message"]
    if bad_key:
        assert bad_key not in stb_kwargs["error_message"]
    assert pilot_env.events.call_args_list[1].kwargs["final_provider"] == "codex"


def test_wire_level_pilot_chain_stb_to_codex_to_agy_contract(monkeypatch):
    """Offline wire-level verification of headers, endpoints, model checks, and call order."""
    fp = _make_fanpage()
    art = _make_article()
    gw_secret = "gw-secret-token"
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.should.be.ignored:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.should.be.ignored:8888")

    monkeypatch.setattr(
        stb_copywriter, "get_stb_copywriter_endpoint",
        lambda: SimpleNamespace(url="http://stb.local/v1/chat/completions"),
    )
    call_order = []

    def fake_stb(ep, prompt):
        call_order.append("stb")
        raise _stb_error("busy")

    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", fake_stb)

    status_requests = []
    status_client_kwargs = {}
    real_client = httpx.Client

    def status_handler(request: httpx.Request) -> httpx.Response:
        call_order.append("agy_status")
        status_requests.append(request)
        return httpx.Response(200, json={"agy_only_supported": True, "model": "gemini-4-hydrogen-low"})

    def fake_httpx_client(**kwargs):
        status_client_kwargs.update(kwargs)
        return real_client(transport=httpx.MockTransport(status_handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_httpx_client)

    openai_init_calls = []
    openai_post_calls = []

    class FakeCompletions:
        def create(self, **kw):
            openai_post_calls.append(kw)
            headers = kw.get("extra_headers") or {}
            if headers.get("X-Agy-Bypass") == "1":
                call_order.append("codex_post")
                raise TimeoutError("codex timed out")
            if headers.get("X-Agy-Only") == "1":
                call_order.append("agy_post")
                return SimpleNamespace(
                    model="agy/gemini-4-hydrogen-low",
                    choices=[SimpleNamespace(message=SimpleNamespace(content=_news_json("AGY **Winner**", "AGY caption")))],
                )
            raise AssertionError(f"Unexpected OpenAI call headers: {headers}")

    class FakeOpenAI:
        def __init__(self, **kw):
            openai_init_calls.append(kw)
            self.chat = SimpleNamespace(completions=FakeCompletions())

    _mock_agy_gateway(
        monkeypatch,
        base_url="http://gw.internal:8097/v1",
        api_key=gw_secret,
        model="FlashFast",
        openai_factory=FakeOpenAI,
    )
    events = MagicMock()
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None,
    )

    assert (parsed[2], provider) == ("AGY **Winner**", "router")
    assert call_order == ["stb", "codex_post", "agy_status", "agy_post"]

    assert openai_init_calls[0]["base_url"] == "http://gw.internal:8097/v1"
    assert openai_init_calls[0]["max_retries"] == 0
    assert openai_post_calls[0]["model"] == "cx/gpt-6-luna"
    assert openai_post_calls[0]["extra_headers"] == {"X-Agy-Bypass": "1"}

    assert len(status_requests) == 1
    assert str(status_requests[0].url) == "http://gw.internal:8097/status"
    assert status_requests[0].headers["Authorization"] == f"Bearer {gw_secret}"
    assert status_client_kwargs["follow_redirects"] is False
    assert status_client_kwargs["trust_env"] is False
    assert isinstance(status_client_kwargs["timeout"], httpx.Timeout)
    assert status_client_kwargs["timeout"].read <= 5.0

    assert openai_init_calls[1]["base_url"] == "http://gw.internal:8097/v1"
    assert openai_init_calls[1]["max_retries"] == 0
    assert openai_post_calls[1]["model"] == "FlashFast"
    assert openai_post_calls[1]["extra_headers"] == {"X-Agy-Only": "1"}
    assert openai_post_calls[1]["max_tokens"] == 8192
    assert openai_post_calls[1]["temperature"] == pytest.approx(0.7)

    assert [c.kwargs["context"] for c in events.call_args_list] == ["news_copy_stb", "news_copy"]
    assert events.call_args_list[1].kwargs["outcome"] == "recovered"
    assert events.call_args_list[1].kwargs["final_provider"] == "agy"


@pytest.mark.parametrize(
    ("base_url", "expected_status_url"),
    [
        ("http://172.17.0.1:8097/v1", "http://172.17.0.1:8097/status"),
        ("http://172.17.0.1:8097/v1/", "http://172.17.0.1:8097/status"),
        ("http://172.17.0.1:8097", "http://172.17.0.1:8097/status"),
        ("https://gw.internal/proxy/v1", "https://gw.internal/proxy/status"),
        ("http://[::1]:8097/v1", "http://[::1]:8097/status"),
    ],
)
def test_agy_only_status_url_resolution(monkeypatch, base_url, expected_status_url):
    seen_urls = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        return httpx.Response(200, json={"agy_only_supported": True})

    _mock_agy_gateway(
        monkeypatch,
        base_url=base_url,
        status_handler=handler,
        openai_factory=lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **ckw: SimpleNamespace(
                        model="agy/gemini-4-hydrogen-low",
                        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
                    )
                )
            )
        ),
    )
    assert ai_caption.call_agy_only("hello") == "ok"
    assert seen_urls == [expected_status_url]


def _raise_timeout(req: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out reading status", request=req)


def _raise_connect(req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=req)


@pytest.mark.parametrize(
    ("status_outcome", "expected_kind"),
    [
        (httpx.Response(200, json={"model": "gemini-4-hydrogen-low"}), "agy_only_unsupported"),
        (httpx.Response(200, json={"agy_only_supported": False}), "agy_only_unsupported"),
        (httpx.Response(200, json={"agy_only_supported": "true"}), "agy_only_unsupported"),
        (httpx.Response(200, json={"agy_only_supported": 1}), "agy_only_unsupported"),
        (httpx.Response(200, json=["not-a-dict"]), "agy_status_malformed"),
        (httpx.Response(200, text="<html>bad json secret_leak</html>"), "agy_status_malformed"),
        (httpx.Response(401, text="secret_auth_leak"), "agy_status_http_401"),
        (httpx.Response(404, text="not found"), "agy_status_http_404"),
        (httpx.Response(503, text="service down"), "agy_status_http_503"),
        (httpx.Response(302, headers={"Location": "https://evil.example/steal"}), "agy_status_redirect"),
        (_raise_timeout, "agy_status_timeout"),
        (_raise_connect, "agy_status_unavailable"),
    ],
)
def test_agy_only_status_errors_skip_chat_post(monkeypatch, caplog, status_outcome, expected_kind):
    secret = "super-secret-gw-token"
    openai_mock = MagicMock()
    handler = status_outcome if callable(status_outcome) else (lambda req: status_outcome)
    _mock_agy_gateway(monkeypatch, api_key=secret, status_handler=handler, openai_factory=openai_mock)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ai_caption.AgyOnlyUnavailable) as exc_info:
            ai_caption.call_agy_only("prompt")

    assert exc_info.value.kind == expected_kind
    openai_mock.assert_not_called()
    assert secret not in str(exc_info.value)
    assert "secret_leak" not in str(exc_info.value)
    assert "evil.example" not in str(exc_info.value)
    assert secret not in caplog.text


@pytest.mark.parametrize("bad_model", ["cx/gpt-6-luna", "FlashFast", "agy/", "agy/   ", "", None])
def test_agy_only_rejects_non_agy_response_model(monkeypatch, bad_model):
    _mock_agy_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        openai_factory=lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **ckw: SimpleNamespace(
                        model=bad_model,
                        choices=[SimpleNamespace(message=SimpleNamespace(content=_news_json("T", "C")))],
                    )
                )
            )
        ),
    )
    with pytest.raises(ai_caption.AgyOnlyUnavailable) as exc_info:
        ai_caption.call_agy_only("prompt")
    assert exc_info.value.kind == "agy_invalid_response_model"


@pytest.mark.parametrize(
    ("agy_effect", "emergency_provider"),
    [
        (ai_caption.AgyOnlyUnavailable("agy_http_503", "AGY scheduled rest"), "router"),
        (ai_caption.AgyOnlyUnavailable("agy_rate_limited", "AGY busy"), "router"),
        (ai_caption.AgyOnlyUnavailable("agy_only_unsupported", "AGY capability unadvertised"), "gemini"),
        (ai_caption.AgyOnlyUnavailable("agy_invalid_response_model", "wrong model"), "router"),
        (TimeoutError("agy read timeout https://secret@internal"), "groq"),
        ("not json RAW_AGY_SECRET_BODY", "router"),
    ],
)
def test_agy_refusal_or_bad_json_continues_immediately_to_emergency_without_terminal_loss_event(
    pilot_env, agy_effect, emergency_provider,
):
    pilot_env.gen_stb.side_effect = _stb_error("busy", "stb_secret_detail")
    pilot_env.codex.side_effect = RuntimeError("codex upstream https://secret@internal/body")
    if isinstance(agy_effect, Exception):
        pilot_env.agy.side_effect = agy_effect
    else:
        pilot_env.agy.return_value = agy_effect

    pilot_env.router.return_value = (
        ("news", False, "Emergency title", "Sub", "Emergency cap"),
        emergency_provider,
    )

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )

    assert (parsed[2], provider) == ("Emergency title", emergency_provider)
    pilot_env.gen_stb.assert_called_once()
    pilot_env.codex.assert_called_once()
    pilot_env.agy.assert_called_once()
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_called_once()
    assert pilot_env.router.call_args.kwargs["skip_codex"] is True
    assert pilot_env.router.call_args.kwargs["context"] == "news_copy"
    # No terminal loss event recorded before emergency ran
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb"]
    assert pilot_env.events.call_args_list[0].kwargs["outcome"] == "fallback"


@pytest.mark.parametrize("all_dead", [False, True])
@pytest.mark.parametrize("default_model", ["FlashFast", "cx/gpt-6-luna"])
def test_skip_codex_filters_cx_candidates_in_generate_caption_and_parse_recovery(
    monkeypatch, all_dead, default_model,
):
    _mock_agy_gateway(monkeypatch, model=default_model)
    monkeypatch.setattr("app.services.model_health.is_dead", lambda m: all_dead)
    monkeypatch.setattr("app.services.model_health.note_failure", MagicMock())

    # 1) generate_caption(skip_codex=True, bypass_agy=True) skips all cx/* before dead-list fallback
    tried_models = []

    def fake_call_router(prompt, model=None, timeout=75.0, temperature=0.7, *, bypass_agy=False, agy_only=False):
        assert bypass_agy is True
        assert agy_only is False
        effective = model or default_model
        tried_models.append(effective)
        raise TimeoutError(f"{effective} failed")

    monkeypatch.setattr(ai_caption, "_call_router", fake_call_router)
    monkeypatch.setattr(ai_caption, "_is_switched_to_groq", lambda: False)
    monkeypatch.setattr(ai_caption, "_gemini_failures", lambda: 0)
    monkeypatch.setattr(ai_caption, "_reset_gemini_failures", MagicMock())
    monkeypatch.setattr(ai_caption, "_call_gemini", MagicMock(return_value="Gemini emergency caption"))

    text, prov = ai_caption.generate_caption("prompt", bypass_agy=True, skip_codex=True)
    assert (text, prov) == ("Gemini emergency caption", "gemini")
    assert tried_models
    assert not any(m.startswith("cx/") for m in tried_models)

    # 2) _generate_with_fallback(skip_codex=True) filters cx/* in explicit parse-recovery list
    recovery_models = []
    monkeypatch.setattr(
        news_copywriter,
        "generate_caption",
        lambda *a, **kw: (
            ("Gemini final", "gemini")
            if kw.get("force_provider") == "gemini"
            else ("NOT_JSON", "router")
        ),
    )
    monkeypatch.setattr(
        ai_caption,
        "call_router_model",
        lambda p, m, bypass_agy=False: (recovery_models.append((m, bypass_agy)), "STILL_NOT_JSON")[1],
    )
    events = MagicMock()
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    res, prov = news_copywriter._generate_with_fallback(
        "prompt",
        lambda raw: {"ok": True} if raw == "Gemini final" else (_ for _ in ()).throw(ValueError("bad json")),
        context="news_copy",
        skip_codex=True,
    )
    assert (res, prov) == ({"ok": True}, "gemini")
    assert recovery_models
    assert all(bypass is True and not m.startswith("cx/") for m, bypass in recovery_models)
    assert events.call_args.kwargs["outcome"] == "recovered"
    assert events.call_args.kwargs["final_provider"] == "gemini"


@pytest.mark.parametrize(
    "agy_mode",
    ["scheduled_rest", "unadvertised_capability", "bad_json"],
)
def test_wire_level_pilot_chain_emergency_fallback_without_repeating_codex_or_agy(monkeypatch, agy_mode):
    """End-to-end offline wire test: STB -> 1x Codex -> 1x AGY -> immediate emergency non-cx route."""
    fp = _make_fanpage()
    art = _make_article()
    monkeypatch.setattr(
        stb_copywriter, "get_stb_copywriter_endpoint",
        lambda: SimpleNamespace(url="http://stb.local/v1/chat/completions"),
    )

    call_log = []

    def fake_stb(ep, prompt):
        call_log.append(("stb", "auto"))
        raise _stb_error("busy")

    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", fake_stb)

    def status_handler(req: httpx.Request) -> httpx.Response:
        call_log.append(("agy_status", str(req.url)))
        if agy_mode == "unadvertised_capability":
            return httpx.Response(200, json={"model": "gemini-4-hydrogen-low"})
        return httpx.Response(
            200,
            json={
                "agy_only_supported": True,
                "accounts": {"app1": {"would_refuse": "cooldown" if agy_mode == "scheduled_rest" else None}},
            },
        )

    class FakeCompletions:
        def create(self, **kw):
            headers = kw.get("extra_headers") or {}
            model = kw["model"]
            if headers.get("X-Agy-Only") == "1":
                call_log.append(("agy_post", model))
                if agy_mode == "scheduled_rest":
                    raise RuntimeError("HTTP 503 AGY scheduled rest")
                return SimpleNamespace(
                    model="agy/gemini-4-hydrogen-low",
                    choices=[SimpleNamespace(message=SimpleNamespace(content="BAD_AGY_JSON"))],
                )
            assert headers.get("X-Agy-Bypass") == "1"
            call_log.append(("router_post", model))
            if model == nine_router.CODEX_FALLBACK_MODEL:
                raise TimeoutError("codex timeout")
            return SimpleNamespace(
                model=model,
                choices=[SimpleNamespace(message=SimpleNamespace(content=_news_json("Emergency **FlashFast**", "Emergency cap")))],
            )

    _mock_agy_gateway(
        monkeypatch,
        base_url="http://gw.internal:8097/v1",
        api_key="gw-secret",
        model="FlashFast",
        status_handler=status_handler,
        openai_factory=lambda **kw: SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
    )
    monkeypatch.setattr("app.services.model_health.is_dead", lambda m: False)
    events = MagicMock()
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None,
    )

    assert (parsed[2], provider) == ("Emergency **FlashFast**", "router")
    codex_calls = [c for c in call_log if c == ("router_post", nine_router.CODEX_FALLBACK_MODEL)]
    agy_post_calls = [c for c in call_log if c[0] == "agy_post"]
    emergency_calls = [c for c in call_log if c == ("router_post", "FlashFast")]
    assert len(codex_calls) == 1
    assert len(emergency_calls) == 1
    if agy_mode == "unadvertised_capability":
        assert agy_post_calls == []
    else:
        assert len(agy_post_calls) == 1
    assert [c.kwargs["context"] for c in events.call_args_list] == ["news_copy_stb", "news_copy"]
    assert events.call_args_list[0].kwargs["outcome"] == "fallback"
    assert events.call_args_list[1].kwargs["outcome"] == "success"
    assert events.call_args_list[1].kwargs["final_provider"] == "router"


def test_emergency_terminal_failure_still_raises_for_task_retry(monkeypatch, pilot_env):
    pilot_env.gen_stb.side_effect = _stb_error("busy")
    pilot_env.codex.side_effect = TimeoutError("codex timeout")
    pilot_env.agy.side_effect = ai_caption.AgyOnlyUnavailable("agy_http_503", "resting")
    pilot_env.router.side_effect = RuntimeError("All AI providers failed")

    with pytest.raises(RuntimeError, match="All AI providers failed"):
        news_copywriter._generate_news_with_fallback(
            "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
            endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
        )

    assert pilot_env.router.call_args.kwargs["skip_codex"] is True
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb"]


def test_title_correction_retry_uses_pilot_and_emergency_fallback(monkeypatch, pilot_env):
    long_title = "Marc Marquez secures sensational and dominant **Aragon Grand Prix pole**"
    short_title = "Marquez storms to **Aragon pole**"
    first_reply = _news_json(long_title, "First caption", "First sub")
    short_reply = _news_json(short_title, "Retry caption", "Retry sub")
    monkeypatch.setattr(gptcli_client, "get_news_copy_endpoint", lambda db: None)

    # 1) Initial STB over budget -> retry STB fails -> Codex fails -> AGY fails -> emergency recovers short title
    pilot_env.gen_stb.side_effect = [first_reply, _stb_error("busy")]
    pilot_env.codex.side_effect = TimeoutError("codex timeout")
    pilot_env.agy.side_effect = ai_caption.AgyOnlyUnavailable("agy_http_503", "resting")
    pilot_env.router.return_value = (news_copywriter._parse_news_copy(short_reply), "gemini")

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", side_effect=lambda db, f, cat: 45 if cat == "news" else None):
        res = news_copywriter.generate_news_copy(pilot_env.fp, pilot_env.art)

    assert (res.title, res.subtitle, res.caption, res.provider) == (short_title, "First sub", "First caption", "gemini")
    assert pilot_env.router.call_args.kwargs["context"] == "news_copy_retry"
    assert pilot_env.router.call_args.kwargs["skip_codex"] is True

    # 2) All retry providers including emergency fail -> keeps first STB answer
    pilot_env.events.reset_mock()
    pilot_env.router.reset_mock()
    pilot_env.gen_stb.side_effect = [first_reply, _stb_error("busy")]
    pilot_env.router.side_effect = RuntimeError("emergency failed")

    with patch("app.database.SessionLocal", return_value=MagicMock()), \
         patch("app.services.news_copywriter.template_title_fit_chars", side_effect=lambda db, f, cat: 45 if cat == "news" else None):
        res_kept = news_copywriter.generate_news_copy(pilot_env.fp, pilot_env.art)

    assert (res_kept.title, res_kept.provider) == (long_title, None)
    assert [c.kwargs["context"] for c in pilot_env.events.call_args_list] == ["news_copy_stb", "news_copy_retry_stb"]


def test_pilot_telemetry_persists_codex_and_agy_providers_in_sqlite(sqlite_session, monkeypatch):
    from app import database as app_database

    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=sqlite_session.get_bind())
    monkeypatch.setattr(app_database, "SessionLocal", SessionFactory)

    fp = TargetFanpage(
        name="Telemetry Page",
        is_active=True,
        mode2_publish_mode=PublishMode.manual_review,
        mode2_gallery_niches=["F1"],
    )
    sqlite_session.add(fp)
    sqlite_session.commit()
    art = SimpleNamespace(id=None)

    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: SimpleNamespace(url="http://stb.local/v1/chat/completions"))
    monkeypatch.setattr(stb_copywriter, "generate_stb_copy", MagicMock(side_effect=_stb_error("busy")))

    monkeypatch.setattr(ai_caption, "call_router_model", MagicMock(return_value=_news_json("Codex Headline")))
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None, db=sqlite_session,
    )
    assert (parsed[2], provider) == ("Codex Headline", "router")

    monkeypatch.setattr(ai_caption, "call_router_model", MagicMock(side_effect=TimeoutError("timeout")))
    monkeypatch.setattr(ai_caption, "call_agy_only", MagicMock(return_value=_news_json("AGY Headline")))
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=fp, article=art, context="news_copy",
        endpoint=None, thread=None, db=sqlite_session,
    )
    assert (parsed[2], provider) == ("AGY Headline", "router")

    rows = sqlite_session.query(AICopyEvent).order_by(AICopyEvent.id.asc()).all()
    assert [(r.context, r.outcome, r.final_provider) for r in rows] == [
        ("news_copy_stb", "fallback", None),
        ("news_copy", "success", "codex"),
        ("news_copy_stb", "fallback", None),
        ("news_copy", "recovered", "agy"),
    ]


_RECOVERED_COPY_JSON = (
    '{"type":"news","is_breaking":false,"title":"**Headline**",'
    '"subtitle":"Supporting line",'
    '"caption":"First paragraph.\\n\\nActual {brace} and \\"verbatim quote\\"."}'
)
_RECOVERED_COPY_TUPLE = (
    "news",
    False,
    "**Headline**",
    "Supporting line",
    'First paragraph.\n\nActual {brace} and "verbatim quote".',
)


_RECOVERED_COPY_RAW_NL_JSON = _RECOVERED_COPY_JSON.replace("First paragraph.\\n\\n", "First line.\n")


@pytest.mark.parametrize(
    "raw_reply",
    [
        f"Format {{metadata}}.\n<answer>{_RECOVERED_COPY_JSON}</answer>\nNotes {{end}}",
        f'{{"debug":true}}\n```json\n{_RECOVERED_COPY_JSON}\n```',
        f"<answer>\n{_RECOVERED_COPY_RAW_NL_JSON}\n</answer>",
    ],
)
def test_stb_recovers_single_top_level_copy_from_wrappers_and_noise(pilot_env, raw_reply):
    pilot_env.gen_stb.return_value = raw_reply

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )

    expected = (
        _RECOVERED_COPY_TUPLE
        if "First paragraph" in raw_reply
        else (*_RECOVERED_COPY_TUPLE[:4], 'First line.\nActual {brace} and "verbatim quote".')
    )
    assert (parsed, provider) == (expected, None)
    pilot_env.gen_stb.assert_called_once()
    for fallback_mock in (pilot_env.codex, pilot_env.agy, pilot_env.chatgpt, pilot_env.router):
        fallback_mock.assert_not_called()
    stb_event = pilot_env.events.call_args.kwargs
    assert (stb_event["context"], stb_event["outcome"], stb_event["final_provider"], stb_event["error_message"]) == (
        "news_copy_stb", "success", "stb", None,
    )


@pytest.mark.parametrize(
    ("bad_reply", "expected_category"),
    [
        # Incomplete / truncated payload and incomplete recovered fields
        (
            'Format {metadata}.\n<answer>{"type":"news","is_breaking":false,"title":"**Headline**","subtitle":"Sub","caption":"SECRET_TRUNCATED',
            "json_syntax",
        ),
        ('{"debug":true}\n{"type":"news","is_breaking":false,"title":"SECRET_ONLY_TITLE"}', "invalid_fields"),
        # Ambiguous two complete news copies
        (f"{_RECOVERED_COPY_JSON}\n{_RECOVERED_COPY_JSON}", "ambiguous_candidates"),
        # Nested copy in structured object/array (surrounding noise exercises recovery)
        (f'{{"result":{_RECOVERED_COPY_JSON}}}', "missing_object"),
        (f'Format {{metadata}}.\n[{_RECOVERED_COPY_JSON}]', "missing_object"),
        (f'[{{"meta":1}},{_RECOVERED_COPY_JSON},{{"broken":', "json_syntax"),
        ("Format {metadata}.\n" + "[" * 1500 + "0" + "]" * 1500, "json_syntax"),
        # Schema echoes (syntax-broken true|false and surrounded ellipsis fields)
        ('{"type":"news|quote","is_breaking":true|false,"title":"...","subtitle":"...","caption":"..."}', "json_syntax"),
        ('Format {metadata}.\n{"type":"news|quote","is_breaking":false,"title":"...","subtitle":"...","caption":"..."}', "invalid_fields"),
        # Prose-only output
        ("Sorry, SECRET_PROSE_ONLY_LEAK cannot generate JSON right now.", "missing_object"),
    ],
)
def test_stb_rejects_ambiguous_nested_truncated_or_schema_echo_with_sanitized_log(
    pilot_env, caplog, bad_reply, expected_category,
):
    secret_prompt = "PROMPT_SECRET_ARTICLE_CONTENT_DO_NOT_LOG"
    pilot_env.gen_stb.return_value = bad_reply
    pilot_env.codex.side_effect = TimeoutError("codex timeout")

    with caplog.at_level(logging.WARNING, logger="app.services.news_copywriter"):
        parsed, provider = news_copywriter._generate_news_with_fallback(
            secret_prompt, None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
            endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
        )

    assert (parsed[2], provider) == ("AGY title", "router")
    pilot_env.gen_stb.assert_called_once()
    pilot_env.codex.assert_called_once_with(secret_prompt, nine_router.CODEX_FALLBACK_MODEL, bypass_agy=True)
    pilot_env.agy.assert_called_once_with(secret_prompt)
    pilot_env.chatgpt.assert_not_called()
    pilot_env.router.assert_not_called()

    stb_event = pilot_env.events.call_args_list[0].kwargs
    assert (stb_event["context"], stb_event["outcome"], stb_event["error_message"]) == (
        "news_copy_stb", "fallback", "invalid_news_copy",
    )

    stb_logs = [rec.getMessage() for rec in caplog.records if "STB news copy parse failed" in rec.getMessage()]
    assert len(stb_logs) == 1
    diag_msg = stb_logs[0]
    assert f"category={expected_category}" in diag_msg
    for forbidden in ("SECRET_", "PROMPT_SECRET", "Marc Marquez dominates", "no JSON object", "AI output missing", "Expecting", "JSONDecodeError"):
        assert forbidden not in diag_msg


def test_stb_custom_parse_fn_and_fallback_parsers_unchanged(pilot_env, caplog):
    def custom_parser(raw: str):
        if raw.startswith("CUSTOM:"):
            return {"raw": raw}
        raise ValueError("bad custom payload")

    pilot_env.gen_stb.return_value = _RECOVERED_COPY_JSON
    pilot_env.codex.return_value = "CUSTOM:codex"
    with caplog.at_level(logging.WARNING, logger="app.services.news_copywriter"):
        parsed, provider = news_copywriter._generate_news_with_fallback(
            "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
            endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
            parse_fn=custom_parser, invalid_output_reason="invalid_custom_copy",
        )
    assert (parsed, provider) == ({"raw": "CUSTOM:codex"}, "router")
    assert pilot_env.events.call_args_list[0].kwargs["error_message"] == "invalid_custom_copy"
    assert not any("STB news copy parse failed" in r.getMessage() for r in caplog.records)

    # Fallback providers keep legacy _parse_news_copy (no STB recovery on Codex)
    pilot_env.gen_stb.return_value = "prose only"
    pilot_env.codex.return_value = f"Format {{metadata}}.\n{_RECOVERED_COPY_JSON}\nNotes {{end}}"
    pilot_env.agy.return_value = '{"title":"AGY legacy","caption":"AGY legacy cap"}'
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt", None, fanpage=pilot_env.fp, article=pilot_env.art, context="news_copy",
        endpoint=pilot_env.gptcli_ep, thread="news-copy-motogp",
    )
    assert (parsed, provider) == (("news", False, "AGY legacy", "", "AGY legacy cap"), "router")
