from sqlalchemy import Column, Integer, String, Boolean, DateTime, JSON, Text, func
from app.database import Base


class Settings(Base):
    """Singleton settings table — always id=1."""

    __tablename__ = "settings"

    id = Column(Integer, primary_key=True, default=1)

    crawl_interval_minutes = Column(Integer, default=30, nullable=False)
    max_post_age_days = Column(Integer, default=2, nullable=False)

    ai_provider_primary = Column(String(32), default="gemini", nullable=False)
    ai_provider_fallback = Column(String(32), default="groq", nullable=False)

    ai_gemini_api_key_encrypted = Column(String(512), nullable=True)
    ai_groq_api_key_encrypted = Column(String(512), nullable=True)

    storage_base_url = Column(String(256), nullable=True)
    storage_base_path = Column(String(256), nullable=True)

    ai_fallback_after_failures = Column(Integer, default=3, nullable=False)
    ai_fallback_reset_after_minutes = Column(Integer, default=15, nullable=False)

    repliz_access_key_encrypted = Column(String(512), nullable=True)
    repliz_secret_key_encrypted = Column(String(512), nullable=True)

    telegram_bot_token_encrypted = Column(String(512), nullable=True)
    telegram_chat_id = Column(String(64), nullable=True)

    # ── Scraper mode ──────────────────────────────────────────────────────────
    # Deprecated: all scraper modes ("auto", "instagrapi", "flashapi", "viewer")
    # resolve to login-free web viewers at runtime. Column kept for compatibility.
    scraper_mode = Column(String(32), default="auto", nullable=False, server_default="auto")
    flashapi_api_key_encrypted = Column(String(512), nullable=True)  # legacy, unused

    # ── News-scraper proxy pool ───────────────────────────────────────────────
    # One proxy per line (e.g. http://user:pass@host:port). The news scraper
    # picks one at random per request. Trailing labels after the URL are ignored.
    scraper_proxies = Column(Text, nullable=True)

    # ── News-scraper relay pool ───────────────────────────────────────────────
    # One relay base URL per line (e.g. a Vercel/Cloudflare Worker deployment
    # that fetches `x-relay-target` and returns the raw response). Tried as a
    # fallback after the proxy pool — see app/services/relay_pool.py.
    scraper_relays = Column(Text, nullable=True)

    # ── Gallery image scraping ────────────────────────────────────────────────
    # Global kill switch — pauses the scheduled sweep (download_all_keywords)
    # entirely. Does NOT block an explicit "Download Now" from the UI.
    gallery_scraping_paused = Column(Boolean, default=False, nullable=False, server_default="false")
    gallery_block_f1_cars = Column(Boolean, default=True, nullable=False, server_default="true")
    # Last-used text for the manual "Run AI Filter" tool on the Gallery page
    # (app/tasks/gallery_downloader.scan_gallery_closeup_filter) — remembered
    # so the admin doesn't have to retype it every time; not itself used to
    # drive any automatic behavior.
    gallery_ai_filter_last_criteria = Column(Text, nullable=True)

    # ── 9Router (primary AI, OpenAI-compatible) ───────────────────────────────
    # When set here, these override the NINE_ROUTER_* env vars. Base URL should
    # end with /v1; model e.g. "ag/claude-sonnet-4-6" or a combo name.
    nine_router_base_url = Column(String(256), nullable=True)
    nine_router_api_key_encrypted = Column(String(512), nullable=True)
    nine_router_model = Column(String(128), nullable=True)
    # Model/combo used specifically for Mode 4 discussion/hot-take copy
    # (news_copywriter.generate_discussion_copy / factcheck_discussion_claim)
    # — separate from nine_router_model so a stronger combo route can be
    # dialed in for this one feature without affecting news copy (Mode 2),
    # and swapped back from the Settings UI if it misbehaves (see
    # nine_router.py's NineRouterConfig.discussion_model). NULL falls back
    # to _DEFAULT_DISCUSSION_MODEL ("smart-combo").
    nine_router_discussion_model = Column(String(128), nullable=True)

    # ── YouTube (Mode 7) ──────────────────────────────────────────────────────
    # Optional: the VPS reached YouTube without either (verified 2026-09-25),
    # these are the fallback if YouTube starts bot-walling it. Cookies are a
    # burner Google account's Netscape cookies.txt, Fernet-encrypted (Text —
    # far larger than the 512-char secret columns above). One sticky proxy,
    # not a pool: an account's cookies hopping across IPs looks MORE suspect.
    youtube_cookies_encrypted = Column(Text, nullable=True)
    youtube_proxy = Column(String(512), nullable=True)
    # Circuit breaker: set when YouTube bot-walls/403s us — every YouTube
    # task pauses until this time instead of hammering it (yt_downloader).
    youtube_blocked_until = Column(DateTime, nullable=True)
    youtube_last_error = Column(Text, nullable=True)

    metrics_ingestion_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    metrics_plan_status = Column(String(32), nullable=True)
    metrics_plan_checked_at = Column(DateTime, nullable=True)
    metrics_last_error = Column(Text, nullable=True)

    ai_video_worker_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    ai_video_vision_qc_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    ai_video_credit_reserve = Column(Integer, default=0, nullable=False, server_default="0")
    # Who researches Mode 8 ideas: "muse" (research desk API) or "hermes". Muse only gets work
    # when it is the researcher; "pilot" mode holds its ideas for review instead of producing them.
    ai_video_researcher = Column(String(16), default="muse", nullable=False, server_default="muse")
    muse_research_mode = Column(String(16), default="pilot", nullable=False, server_default="pilot")
    muse_pilot_packs = Column(Integer, default=3, nullable=False, server_default="3")
    # Each Mode 8 fanpage keeps videos-per-day x this many days of ideas waiting.
    ai_video_idea_bank_days = Column(Integer, default=3, nullable=False, server_default="3")
    # {"f1": {"video_style": [{"url", "note"}], "topic_signals": [...]}, "motogp": {...}}; NULL = built-in defaults
    research_references = Column(JSON, nullable=True)
    research_last_report = Column(JSON, nullable=True)
    # ── Viral Radar ───────────────────────────────────────────────────────────
    radar_sleep_start_wib = Column(Integer, nullable=True)
    radar_sleep_end_wib = Column(Integer, nullable=True)
    radar_very_hot_interval_min = Column(Integer, default=8, nullable=False, server_default="8")
    radar_hot_interval_min = Column(Integer, default=12, nullable=False, server_default="12")
    radar_cold_interval_min = Column(Integer, default=50, nullable=False, server_default="50")
    radar_hot_window_h = Column(Integer, default=2, nullable=False, server_default="2")
    radar_track_max_age_h = Column(Integer, default=48, nullable=False, server_default="48")
    radar_story_sharing = Column(String(16), default="shared", nullable=False, server_default="shared")
    radar_share_max = Column(Integer, default=0, nullable=False, server_default="0")
    radar_news_stagger_max_min = Column(Integer, default=10, nullable=False, server_default="10")

    # ── Visual Engine ─────────────────────────────────────────────────────────
    visual_engine_daily_max = Column(Integer, default=60, nullable=False, server_default="60")

    # gpt-cli engine (owner plan 2026-10-17): ChatGPT web via gpt serve is the primary image engine,
    # Codex (9Router cx/*) shares the load and is the fallback. Switch off = old behaviour exactly.
    gptcli_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    gptcli_base_url = Column(String(256), default="http://172.17.0.1:8099", nullable=False, server_default="http://172.17.0.1:8099")
    gptcli_token_encrypted = Column(String(512), nullable=True)
    # Empty list = every fanpage; otherwise only these fanpage ids. JSON (not ARRAY) so SQLite tests work.
    gptcli_fanpage_ids = Column(JSON, default=list, nullable=False, server_default="[]")
    gptcli_thread = Column(String(64), default="studio", nullable=False, server_default="studio")
    gptcli_size = Column(String(16), default="1080x1350", nullable=False, server_default="1080x1350")

    news_copy_chatgpt_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    news_copy_chatgpt_base_url = Column(String(256), nullable=False, server_default="http://172.17.0.1:8101")
    news_copy_chatgpt_profile = Column(String(64), nullable=False, server_default="kedua")
    news_copy_chatgpt_token_encrypted = Column(String(512), nullable=True)
    pro_poster_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    pro_poster_fanpage_ids = Column(JSON, default=list, nullable=False, server_default="[]")
    local_layout_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    # Argon prompt polish (Mode 8): gemini-web-serve on the VPS host (Gemini web cookie client via the phone proxy).
    prompt_polish_base_url = Column(String(256), default="http://172.17.0.1:8098", nullable=False, server_default="http://172.17.0.1:8098")
    prompt_polish_token_encrypted = Column(String(512), nullable=True)
    prompt_polish_model = Column(String(64), default="gemini-argon", nullable=False, server_default="gemini-argon")
    ai_day_start = Column(String(5), default="05:30", nullable=False, server_default="05:30")  # WIB; = gpt serve sleep end
    ai_night_start = Column(String(5), default="00:00", nullable=False, server_default="00:00")  # WIB; = gpt serve sleep start
    codex_share_percent = Column(Integer, default=35, nullable=False, server_default="35")
    codex_share_window_jobs = Column(Integer, default=40, nullable=False, server_default="40")
    codex_overflow_queue_len = Column(Integer, default=3, nullable=False, server_default="3")
    codex_share_max_pct = Column(Integer, default=60, nullable=False, server_default="60")
    codex_fallback_max_pct = Column(Integer, default=85, nullable=False, server_default="85")
    codex_night_max_pct = Column(Integer, default=70, nullable=False, server_default="70")
    codex_rest_pct = Column(Integer, default=95, nullable=False, server_default="95")
    codex_window_capacity_est = Column(Integer, default=60, nullable=False, server_default="60")
    codex_night_min_gap_s = Column(Integer, default=240, nullable=False, server_default="240")
    codex_night_gap_jitter_s = Column(Integer, default=60, nullable=False, server_default="60")
    codex_usage_url = Column(String(512), nullable=True)

    # ── Gallery Labeling ──────────────────────────────────────────────────────
    gallery_labeling_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    gallery_labeling_daily_cap = Column(Integer, default=1000, nullable=False, server_default="1000")
    gallery_new_labeler = Column(String(16), default="app", nullable=False, server_default="app")
    gallery_muse_fallback_hours = Column(Integer, default=6, nullable=False, server_default="6")
    gallery_labeling_since = Column(DateTime, nullable=True)

    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
