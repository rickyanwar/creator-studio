import logging

from fastapi import APIRouter, HTTPException

from app.api.deps import CurrentUser, DB
from app.schemas.settings import SettingsUpdate, SettingsOut, ReplizTestRequest, ProxyTestRequest, RelayTestRequest
from app.services.proxy_pool import parse_proxies
from app.services import research_desk
from app.services.relay_pool import parse_relays, RELAY_TARGET_HEADER

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])


def _get_or_create_settings(db):
    from app.models.settings import Settings

    row = db.query(Settings).filter_by(id=1).first()
    if not row:
        row = Settings(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


@router.get("", response_model=SettingsOut)
def get_settings(db: DB, _: CurrentUser):
    from datetime import datetime, timezone
    from app.models.gallery import GalleryImage

    row = _get_or_create_settings(db)

    # Gallery labeling stats
    labels_today = 0
    labels_total = 0
    labels_pending = 0
    labels_failed = 0
    try:
        now_utc = datetime.now(timezone.utc)
        today_start = datetime(now_utc.year, now_utc.month, now_utc.day)
        labels_today = (
            db.query(GalleryImage)
            .filter(GalleryImage.labeled_at >= today_start)
            .count()
        )
        labels_total_query = db.query(GalleryImage).filter(GalleryImage.labeled_at.isnot(None))
        if row.gallery_labeling_since:
            labels_total_query = labels_total_query.filter(GalleryImage.downloaded_at >= row.gallery_labeling_since)
        labels_total = labels_total_query.count()

        pending_query = db.query(GalleryImage).filter(
            GalleryImage.is_deleted == False,
            GalleryImage.labeled_at.is_(None),
            GalleryImage.label_attempts < 3,
        )
        if row.gallery_labeling_since:
            pending_query = pending_query.filter(GalleryImage.downloaded_at >= row.gallery_labeling_since)
        else:
            pending_query = pending_query.filter(False)
        labels_pending = pending_query.count()

        failed_query = db.query(GalleryImage).filter(
            GalleryImage.is_deleted == False,
            GalleryImage.labeled_at.is_(None),
            GalleryImage.label_attempts >= 3,
        )
        if row.gallery_labeling_since:
            failed_query = failed_query.filter(GalleryImage.downloaded_at >= row.gallery_labeling_since)
        labels_failed = failed_query.count()
    except Exception:
        pass

    try:
        research_last_call_at = research_desk.last_call_at(db)
    except Exception:
        research_last_call_at = None

    return SettingsOut(
        crawl_interval_minutes=row.crawl_interval_minutes,
        max_post_age_days=row.max_post_age_days if row.max_post_age_days is not None else 3,
        ai_provider_primary=row.ai_provider_primary,
        ai_provider_fallback=row.ai_provider_fallback,
        storage_base_url=row.storage_base_url,
        storage_base_path=row.storage_base_path,
        ai_fallback_after_failures=row.ai_fallback_after_failures,
        ai_fallback_reset_after_minutes=row.ai_fallback_reset_after_minutes,
        has_gemini_key=bool(row.ai_gemini_api_key_encrypted),
        has_groq_key=bool(row.ai_groq_api_key_encrypted),
        has_repliz_keys=bool(row.repliz_access_key_encrypted and row.repliz_secret_key_encrypted),
        has_telegram_token=bool(row.telegram_bot_token_encrypted),
        telegram_chat_id=row.telegram_chat_id,
        scraper_mode=row.scraper_mode or "auto",
        scraper_proxies=row.scraper_proxies,
        scraper_proxy_count=len(parse_proxies(row.scraper_proxies)),
        scraper_relays=row.scraper_relays,
        scraper_relay_count=len(parse_relays(row.scraper_relays)),
        gallery_scraping_paused=row.gallery_scraping_paused,
        gallery_block_f1_cars=getattr(row, "gallery_block_f1_cars", True) if getattr(row, "gallery_block_f1_cars", None) is not None else True,
        gallery_ai_filter_last_criteria=row.gallery_ai_filter_last_criteria,
        nine_router_base_url=row.nine_router_base_url,
        nine_router_model=row.nine_router_model,
        nine_router_discussion_model=row.nine_router_discussion_model,
        has_nine_router_key=bool(row.nine_router_api_key_encrypted),
        has_youtube_cookies=bool(row.youtube_cookies_encrypted),
        youtube_proxy=row.youtube_proxy,
        youtube_blocked_until=row.youtube_blocked_until,
        youtube_last_error=row.youtube_last_error,
        ai_video_worker_enabled=row.ai_video_worker_enabled,
        ai_video_vision_qc_enabled=row.ai_video_vision_qc_enabled,
        ai_video_credit_reserve=row.ai_video_credit_reserve,
        ai_video_researcher=getattr(row, "ai_video_researcher", None) or "muse",
        muse_research_mode=getattr(row, "muse_research_mode", None) or "pilot",
        muse_pilot_packs=getattr(row, "muse_pilot_packs", None) if getattr(row, "muse_pilot_packs", None) is not None else 3,
        ai_video_idea_bank_days=getattr(row, "ai_video_idea_bank_days", None) if getattr(row, "ai_video_idea_bank_days", None) is not None else 3,
        research_references=research_desk.effective_references(row),
        research_last_report=getattr(row, "research_last_report", None),
        research_last_call_at=research_last_call_at,
        radar_sleep_start_wib=row.radar_sleep_start_wib,
        radar_sleep_end_wib=row.radar_sleep_end_wib,
        radar_very_hot_interval_min=row.radar_very_hot_interval_min,
        radar_hot_interval_min=row.radar_hot_interval_min,
        radar_cold_interval_min=row.radar_cold_interval_min,
        radar_hot_window_h=row.radar_hot_window_h,
        radar_track_max_age_h=row.radar_track_max_age_h,
        radar_story_sharing=row.radar_story_sharing,
        radar_share_max=row.radar_share_max,
        radar_news_stagger_max_min=row.radar_news_stagger_max_min,
        gallery_labeling_enabled=getattr(row, "gallery_labeling_enabled", False),
        gallery_labeling_daily_cap=getattr(row, "gallery_labeling_daily_cap", 1000),
        gallery_new_labeler=getattr(row, "gallery_new_labeler", "app"),
        gallery_muse_fallback_hours=getattr(row, "gallery_muse_fallback_hours", 6),
        gallery_labeling_since=getattr(row, "gallery_labeling_since", None),
        gallery_labels_today=labels_today,
        gallery_labels_total=labels_total,
        gallery_labels_pending=labels_pending,
        gallery_labels_failed=labels_failed,
        visual_engine_daily_max=getattr(row, "visual_engine_daily_max", 60) if getattr(row, "visual_engine_daily_max", None) is not None else 60,
        gptcli_enabled=getattr(row, "gptcli_enabled", False) if getattr(row, "gptcli_enabled", None) is not None else False,
        gptcli_base_url=getattr(row, "gptcli_base_url", "http://172.17.0.1:8099") or "http://172.17.0.1:8099",
        has_gptcli_token=bool(getattr(row, "gptcli_token_encrypted", None)),
        gptcli_fanpage_ids=list(getattr(row, "gptcli_fanpage_ids", None) or []),
        gptcli_thread=getattr(row, "gptcli_thread", "studio") or "studio",
        gptcli_size=getattr(row, "gptcli_size", "1080x1350") or "1080x1350",
        news_copy_chatgpt_enabled=getattr(row, "news_copy_chatgpt_enabled", False) is True,
        news_copy_chatgpt_base_url=getattr(row, "news_copy_chatgpt_base_url", None) or "http://172.17.0.1:8101",
        news_copy_chatgpt_profile=getattr(row, "news_copy_chatgpt_profile", None) or "kedua",
        has_news_copy_chatgpt_token=bool(getattr(row, "news_copy_chatgpt_token_encrypted", None)),
        ai_day_start=getattr(row, "ai_day_start", "05:30") or "05:30",
        ai_night_start=getattr(row, "ai_night_start", "00:00") or "00:00",
        codex_share_percent=getattr(row, "codex_share_percent", 35) if getattr(row, "codex_share_percent", None) is not None else 35,
        codex_share_window_jobs=getattr(row, "codex_share_window_jobs", 40) if getattr(row, "codex_share_window_jobs", None) is not None else 40,
        codex_overflow_queue_len=getattr(row, "codex_overflow_queue_len", 3) if getattr(row, "codex_overflow_queue_len", None) is not None else 3,
        codex_share_max_pct=getattr(row, "codex_share_max_pct", 60) if getattr(row, "codex_share_max_pct", None) is not None else 60,
        codex_fallback_max_pct=getattr(row, "codex_fallback_max_pct", 85) if getattr(row, "codex_fallback_max_pct", None) is not None else 85,
        codex_night_max_pct=getattr(row, "codex_night_max_pct", 70) if getattr(row, "codex_night_max_pct", None) is not None else 70,
        codex_rest_pct=getattr(row, "codex_rest_pct", 95) if getattr(row, "codex_rest_pct", None) is not None else 95,
        codex_window_capacity_est=getattr(row, "codex_window_capacity_est", 60) if getattr(row, "codex_window_capacity_est", None) is not None else 60,
        codex_night_min_gap_s=getattr(row, "codex_night_min_gap_s", 240) if getattr(row, "codex_night_min_gap_s", None) is not None else 240,
        codex_night_gap_jitter_s=getattr(row, "codex_night_gap_jitter_s", 60) if getattr(row, "codex_night_gap_jitter_s", None) is not None else 60,
        codex_usage_url=getattr(row, "codex_usage_url", None),
        pro_poster_enabled=getattr(row, "pro_poster_enabled", False) or False,
        pro_poster_fanpage_ids=list(getattr(row, "pro_poster_fanpage_ids", None) or []),
        local_layout_enabled=getattr(row, "local_layout_enabled", False) or False,
        prompt_polish_base_url=getattr(row, "prompt_polish_base_url", "http://172.17.0.1:8098") or "http://172.17.0.1:8098",
        has_prompt_polish_token=bool(getattr(row, "prompt_polish_token_encrypted", None)),
        prompt_polish_model=getattr(row, "prompt_polish_model", "gemini-argon") or "gemini-argon",
    )


@router.put("", response_model=SettingsOut)
@router.patch("", response_model=SettingsOut)
def update_settings(body: SettingsUpdate, db: DB, _: CurrentUser):
    from app.services.encryption import encrypt

    row = _get_or_create_settings(db)
    data = body.model_dump(exclude_unset=True)
    was_live = (getattr(row, "muse_research_mode", None) or "pilot") == "live"

    # Handle sensitive fields with encryption
    if "gemini_api_key" in data:
        row.ai_gemini_api_key_encrypted = encrypt(data.pop("gemini_api_key"))
    if "groq_api_key" in data:
        row.ai_groq_api_key_encrypted = encrypt(data.pop("groq_api_key"))
    if "repliz_access_key" in data:
        row.repliz_access_key_encrypted = encrypt(data.pop("repliz_access_key"))
    if "repliz_secret_key" in data:
        row.repliz_secret_key_encrypted = encrypt(data.pop("repliz_secret_key"))
    if "telegram_bot_token" in data:
        row.telegram_bot_token_encrypted = encrypt(data.pop("telegram_bot_token"))
    if "nine_router_api_key" in data:
        row.nine_router_api_key_encrypted = encrypt(data.pop("nine_router_api_key"))
    if "gptcli_token" in data:
        token = (data.pop("gptcli_token") or "").strip()
        row.gptcli_token_encrypted = encrypt(token) if token else None
    if "news_copy_chatgpt_token" in data:
        token = (data.pop("news_copy_chatgpt_token") or "").strip()
        row.news_copy_chatgpt_token_encrypted = encrypt(token) if token else None
    if "news_copy_chatgpt_enabled" in data:
        data["news_copy_chatgpt_enabled"] = data["news_copy_chatgpt_enabled"] is True
    if "news_copy_chatgpt_profile" in data and data["news_copy_chatgpt_profile"] in (None, "utama", "default"):
        raise HTTPException(status_code=400, detail="Choose the designated secondary ChatGPT profile")
    if "news_copy_chatgpt_base_url" in data:
        from urllib.parse import urlsplit

        base_url = (data["news_copy_chatgpt_base_url"] or "").strip().rstrip("/")
        primary_url = (data.get("gptcli_base_url") or row.gptcli_base_url or "").strip().rstrip("/")
        try:
            url = urlsplit(base_url)
            valid = bool(
                url.scheme in ("http", "https") and url.hostname and url.username is None
                and not (url.path or url.query or url.fragment) and url.port != 0
                and base_url != primary_url and not any(c.isspace() for c in base_url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(status_code=400, detail="Enter the origin of the dedicated secondary ChatGPT service")
        data["news_copy_chatgpt_base_url"] = base_url
    if "prompt_polish_token" in data:
        token = (data.pop("prompt_polish_token") or "").strip()
        row.prompt_polish_token_encrypted = encrypt(token) if token else None
    if "youtube_cookies" in data:
        from app.services.yt_downloader import validate_cookies_txt

        cookies = (data.pop("youtube_cookies") or "").strip()
        if cookies:
            problem = validate_cookies_txt(cookies)
            if problem:
                raise HTTPException(status_code=400, detail=problem)
        row.youtube_cookies_encrypted = encrypt(cookies) if cookies else None
    if "youtube_proxy" in data:
        data["youtube_proxy"] = (data["youtube_proxy"] or "").strip() or None

    # Silently ignore legacy flashapi_api_key field if sent by old clients
    data.pop("flashapi_api_key", None)

    if "research_references" in data:
        try:
            data["research_references"] = research_desk.normalize_references(data["research_references"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # Normalise scraper_mode: remap legacy "flashapi" → "viewer"; reject unknowns
    if "scraper_mode" in data:
        mode = data["scraper_mode"]
        if mode == "flashapi":
            data["scraper_mode"] = "viewer"
        elif mode not in ("auto", "instagrapi", "viewer", None):
            raise HTTPException(status_code=400, detail=f"Invalid scraper_mode: must be auto, instagrapi, or viewer")

    # If toggling gallery_labeling_enabled from False to True, set gallery_labeling_since to now()
    if data.get("gallery_labeling_enabled") and not row.gallery_labeling_enabled:
        from datetime import datetime, timezone
        row.gallery_labeling_since = datetime.now(timezone.utc).replace(tzinfo=None)

    if "gptcli_base_url" in data:
        base_url = (data["gptcli_base_url"] or "").strip()
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="gptcli_base_url must start with http:// or https://")
        data["gptcli_base_url"] = base_url.rstrip("/")

    if "prompt_polish_base_url" in data:
        base_url = (data["prompt_polish_base_url"] or "").strip()
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="prompt_polish_base_url must start with http:// or https://")
        data["prompt_polish_base_url"] = base_url.rstrip("/")

    if "prompt_polish_model" in data:
        model = (data["prompt_polish_model"] or "").strip()
        if not model:
            raise HTTPException(status_code=400, detail="prompt_polish_model must not be empty")
        data["prompt_polish_model"] = model

    if "codex_usage_url" in data:
        usage_url = (data["codex_usage_url"] or "").strip()
        if not usage_url:
            data["codex_usage_url"] = None
        else:
            if not (usage_url.startswith("http://") or usage_url.startswith("https://")):
                raise HTTPException(status_code=400, detail="codex_usage_url must start with http:// or https://")
            data["codex_usage_url"] = usage_url

    if "gptcli_fanpage_ids" in data:
        raw_ids = data["gptcli_fanpage_ids"] or []
        data["gptcli_fanpage_ids"] = sorted(set(int(i) for i in raw_ids))

    if "pro_poster_fanpage_ids" in data:
        raw_ids = data["pro_poster_fanpage_ids"] or []
        try:
            data["pro_poster_fanpage_ids"] = sorted(set(int(i) for i in raw_ids))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="pro_poster_fanpage_ids must be a list of integers")

    for field, value in data.items():
        setattr(row, field, value)

    db.commit()

    if not was_live and getattr(row, "muse_research_mode", None) == "live":
        released = research_desk.go_live(db, row)
        logger.info("Muse research switched to live; %s pilot idea(s) released", released)

    # 9Router config is cached in-process — force a re-read after a save
    from app.services.nine_router import clear_cache
    clear_cache()

    return get_settings(db, _)


@router.get("/research-activity")
def research_activity(db: DB, _: CurrentUser, limit: int = 50):
    """Recent research desk (Muse) calls and Muse's notes, newest first."""
    from app.models.research import ResearchFeedback

    notes = db.query(ResearchFeedback).filter(ResearchFeedback.author == "muse").order_by(ResearchFeedback.created_at.desc()).limit(20).all()
    return {
        "calls": research_desk.recent_calls(db, limit=max(1, min(limit, 200))),
        "notes": [{"id": n.id, "created_at": n.created_at, "client_ref": n.client_ref, "message": n.message} for n in notes],
    }


@router.post("/repliz/test")
def test_repliz_credentials(body: ReplizTestRequest, _: CurrentUser):
    """Test Repliz credentials by listing accounts."""
    from app.services.repliz_client import ReplizClient

    try:
        with ReplizClient(access_key=body.access_key, secret_key=body.secret_key) as client:
            accounts = client.list_facebook_accounts()
        return {"ok": True, "fanpages_found": len(accounts)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Repliz API error: {exc}")


@router.post("/proxies/test")
def test_proxies(body: ProxyTestRequest, db: DB, _: CurrentUser):
    """Test each proxy in the pool by fetching an IP-echo endpoint through it.

    Tests the raw text in `body.proxies` if given (so the UI can test unsaved
    edits), otherwise the saved pool. Runs in parallel; returns per-proxy
    alive/dead, exit IP and latency. Credentials are never echoed back."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlparse

    import httpx

    if body.proxies is not None:
        raw = body.proxies
    else:
        row = _get_or_create_settings(db)
        raw = row.scraper_proxies or ""

    proxies = parse_proxies(raw)
    if not proxies:
        return {"results": [], "alive": 0, "total": 0}

    def _test_one(proxy: str) -> dict:
        p = urlparse(proxy)
        label = f"{p.hostname}:{p.port}"
        t0 = time.time()
        try:
            with httpx.Client(proxy=proxy, timeout=8.0) as client:
                r = client.get("https://api.ipify.org?format=json")
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                return {"proxy": label, "ok": True, "ip": r.json().get("ip"), "ms": ms}
            return {"proxy": label, "ok": False, "error": f"HTTP {r.status_code}", "ms": ms}
        except Exception as exc:
            return {"proxy": label, "ok": False, "error": str(exc)[:100], "ms": int((time.time() - t0) * 1000)}

    with ThreadPoolExecutor(max_workers=min(10, len(proxies))) as pool:
        results = list(pool.map(_test_one, proxies))

    return {"results": results, "alive": sum(1 for r in results if r["ok"]), "total": len(results)}


@router.post("/relays/test")
def test_relays(body: RelayTestRequest, db: DB, _: CurrentUser):
    """Test each relay in the pool by asking it to fetch an IP-echo endpoint.

    Tests the raw text in `body.relays` if given (so the UI can test unsaved
    edits), otherwise the saved pool. Runs in parallel; returns per-relay
    alive/dead, the relay's exit IP and latency — the exit IP is worth
    checking (a relay egresses from its own platform, e.g. Vercel's
    datacenter ranges, not a residential IP)."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlparse

    import httpx

    if body.relays is not None:
        raw = body.relays
    else:
        row = _get_or_create_settings(db)
        raw = row.scraper_relays or ""

    relays = parse_relays(raw)
    if not relays:
        return {"results": [], "alive": 0, "total": 0}

    def _test_one(relay: str) -> dict:
        label = urlparse(relay).hostname or relay
        t0 = time.time()
        try:
            with httpx.Client(timeout=15.0) as client:
                r = client.get(relay, headers={RELAY_TARGET_HEADER: "https://api.ipify.org?format=json"})
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                try:
                    ip = r.json().get("ip")
                except Exception:
                    ip = None
                return {"proxy": label, "ok": True, "ip": ip, "ms": ms}
            return {"proxy": label, "ok": False, "error": f"HTTP {r.status_code}", "ms": ms}
        except Exception as exc:
            return {"proxy": label, "ok": False, "error": str(exc)[:100], "ms": int((time.time() - t0) * 1000)}

    with ThreadPoolExecutor(max_workers=min(10, len(relays))) as pool:
        results = list(pool.map(_test_one, relays))

    return {"results": results, "alive": sum(1 for r in results if r["ok"]), "total": len(results)}


@router.post("/youtube/test")
def test_youtube_access(db: DB, _: CurrentUser):
    """Mode 7: one YouTube metadata request with the saved cookies/proxy.
    Success also lifts the circuit-breaker pause."""
    from app.services.yt_downloader import probe_access

    return probe_access(db)


@router.post("/youtube/clear-block")
def clear_youtube_block(db: DB, _: CurrentUser):
    """Mode 7: lift the YouTube pause manually (e.g. after uploading new cookies)."""
    from app.services.yt_downloader import clear_block

    clear_block(db)
    return {"ok": True}


@router.get("/ai-engine-status")
def ai_engine_status(db: DB, _: CurrentUser):
    from datetime import datetime, timezone
    from app.models.ai_copy_events import AICopyEvent
    from app.models.settings import Settings
    from app.services.codex_budget import get_codex_usage
    from app.services.engine_router import codex_share, visual_queue_len, WIB
    from app.services import gptcli_client
    from app.services.gptcli_client import (
        get_gptcli_config,
        gptcli_unavailable_until,
        UNAVAILABLE_REASON_KEY,
    )

    day_start_wib = None
    utc_start_naive = datetime.min
    now = datetime.now(timezone.utc)
    try:
        now_wib = now.astimezone(WIB)
        wib_midnight = datetime(now_wib.year, now_wib.month, now_wib.day, 0, 0, 0, tzinfo=WIB)
        utc_start_naive = wib_midnight.astimezone(timezone.utc).replace(tzinfo=None)
        day_start_wib = wib_midnight.isoformat()
    except Exception as exc:
        logger.warning("ai_engine_status: error computing day_start_wib: %s", exc)

    today = None
    try:
        counts = {
            "gptcli": {"success": 0, "recovered": 0, "failed": 0},
            "9router": {"success": 0, "recovered": 0, "failed": 0},
            "none": {"failed": 0},
            "deferred": 0,
        }
        events = (
            db.query(AICopyEvent.final_provider, AICopyEvent.outcome)
            .filter(
                AICopyEvent.context == "image_gen",
                AICopyEvent.created_at >= utc_start_naive,
            )
            .all()
        )
        for provider, outcome in events:
            if outcome == "deferred":
                counts["deferred"] += 1
                continue
            prov_key = provider or "none"
            if prov_key in counts and isinstance(counts[prov_key], dict):
                if outcome in counts[prov_key]:
                    counts[prov_key][outcome] += 1
                else:
                    counts[prov_key][outcome] = 1
            else:
                counts.setdefault(prov_key, {})[outcome] = counts.setdefault(prov_key, {}).get(outcome, 0) + 1
        today = counts
    except Exception as exc:
        logger.warning("ai_engine_status: error in today stats: %s", exc)
        today = None

    identity_rejects_today = None
    try:
        identity_rejects_today = (
            db.query(AICopyEvent)
            .filter(
                AICopyEvent.context == "image_identity",
                AICopyEvent.outcome == "failed",
                AICopyEvent.created_at >= utc_start_naive,
            )
            .count()
        )
    except Exception as exc:
        logger.warning("ai_engine_status: error in identity_rejects: %s", exc)
        identity_rejects_today = None

    codex_day_share = None
    try:
        settings_row = db.query(Settings).first() if db is not None else None
        window_jobs = getattr(settings_row, "codex_share_window_jobs", 40) or 40
        codex_day_share = round(codex_share(db, window_jobs) * 100, 1)
    except Exception as exc:
        logger.warning("ai_engine_status: error in codex_day_share: %s", exc)
        codex_day_share = None

    codex_usage = None
    try:
        usage = get_codex_usage(db, now)
        codex_usage = {
            "window_pct": usage.window_pct,
            "weekly_pct": usage.weekly_pct,
            "resets_at": usage.resets_at.isoformat() if usage.resets_at is not None else None,
            "source": usage.source,
        }
    except Exception as exc:
        logger.warning("ai_engine_status: error in codex_usage: %s", exc)
        codex_usage = None

    gptcli_unavail_until = None
    gptcli_unavail_reason = None
    try:
        unavail = gptcli_unavailable_until(now)
        if unavail is not None:
            gptcli_unavail_until = unavail.isoformat() if hasattr(unavail, "isoformat") else str(unavail)
            try:
                r = gptcli_client._redis()
                gptcli_unavail_reason = r.get(UNAVAILABLE_REASON_KEY)
            except Exception as exc:
                logger.warning("ai_engine_status: error reading UNAVAILABLE_REASON_KEY: %s", exc)
                gptcli_unavail_reason = None
    except Exception as exc:
        logger.warning("ai_engine_status: error in gptcli_unavailable_until: %s", exc)
        gptcli_unavail_until = None
        gptcli_unavail_reason = None

    v_queue_len = None
    try:
        v_queue_len = visual_queue_len()
    except Exception as exc:
        logger.warning("ai_engine_status: error in visual_queue_len: %s", exc)
        v_queue_len = None

    gptcli_enabled = None
    gptcli_fanpage_ids = None
    try:
        cfg = get_gptcli_config(db)
        gptcli_enabled = cfg.enabled
        gptcli_fanpage_ids = list(cfg.fanpage_ids)
    except Exception as exc:
        logger.warning("ai_engine_status: error in get_gptcli_config: %s", exc)
        gptcli_enabled = None
        gptcli_fanpage_ids = None

    return {
        "day_start_wib": day_start_wib,
        "today": today,
        "identity_rejects_today": identity_rejects_today,
        "codex_day_share": codex_day_share,
        "codex_usage": codex_usage,
        "gptcli_unavailable_until": gptcli_unavail_until,
        "gptcli_unavailable_reason": gptcli_unavail_reason,
        "visual_queue_len": v_queue_len,
        "gptcli_enabled": gptcli_enabled,
        "gptcli_fanpage_ids": gptcli_fanpage_ids,
    }


@router.get("/gptcli/status")
def gptcli_status(db: DB, _: CurrentUser):
    from app.services.gptcli_client import get_gptcli_config, serve_health

    cfg = get_gptcli_config(db)
    health = serve_health(cfg)

    if not health or not isinstance(health, dict):
        return {
            "reachable": False,
            "ok": False,
            "sleeping": False,
            "queue_len": 0,
            "running": False,
            "running_for_s": None,
            "today_count": None,
            "daily_cap": None,
            "quota_until": None,
            "logged_in": None,
            "heartbeat_age_s": None,
        }

    profiles = health.get("profiles")
    profile = {}
    if isinstance(profiles, dict) and profiles:
        first_val = next(iter(profiles.values()))
        if isinstance(first_val, dict):
            profile = first_val

    running = bool(profile.get("running", False))

    raw_running_s = profile.get("running_s")
    if raw_running_s is None:
        raw_running_s = profile.get("running_for_s")
    running_for_s = float(raw_running_s) if raw_running_s is not None else None

    raw_today = profile.get("today_count")
    today_count = int(raw_today) if raw_today is not None else None

    raw_cap = profile.get("soft_cap_daily")
    if raw_cap is None:
        raw_cap = profile.get("daily_cap")
    daily_cap = int(raw_cap) if raw_cap is not None else None

    raw_quota = profile.get("quota_until")
    quota_until = str(raw_quota) if raw_quota is not None else None

    raw_logged_in = profile.get("logged_in")
    logged_in = bool(raw_logged_in) if raw_logged_in is not None else None

    raw_hb = health.get("hb_age_s")
    if raw_hb is None:
        raw_hb = health.get("heartbeat_age_s")
    heartbeat_age_s = float(raw_hb) if raw_hb is not None else None

    return {
        "reachable": True,
        "ok": bool(health.get("ok", False)),
        "sleeping": bool(health.get("sleeping", False)),
        "queue_len": int(health.get("queue_len", 0)),
        "running": running,
        "running_for_s": running_for_s,
        "today_count": today_count,
        "daily_cap": daily_cap,
        "quota_until": quota_until,
        "logged_in": logged_in,
        "heartbeat_age_s": heartbeat_age_s,
    }
