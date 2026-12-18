from functools import lru_cache
from typing import Optional

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── Database ──────────────────────────────────
    database_url: str = "postgresql://reposter:changeme@db:5432/reposter"

    # ── Redis / Celery ────────────────────────────
    redis_url: str = "redis://redis:6379/0"

    # ── Security ──────────────────────────────────
    secret_key: str = "change-me-in-production"
    fernet_key: str = ""  # Required in production; generate with Fernet.generate_key()
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 24

    # ── Admin ─────────────────────────────────────
    admin_username: str = "admin"
    admin_password_hash: str = ""

    # ── Storage ───────────────────────────────────
    storage_base_path: str = "/var/www/media"
    storage_base_url: str = "http://localhost/media"
    # Mode 7 working files (video sections, subtitle cache, and — when YouTube
    # cookies are configured — a transient cookies.txt). Deliberately NOT
    # under storage_base_path: nginx serves that whole tree publicly at /media/.
    yt_private_path: str = "/var/lib/studio-yt"

    # Design render output multiplier — 2 → 2160×2700 (~2K) crisp PNGs.
    design_render_scale: int = 2
    # Use the 9Router vision model to choose the image crop focus point (best for
    # full-bleed portrait templates). Off → OpenCV face/saliency. Adds one vision
    # call per image at render time.
    vision_focus_enabled: bool = True

    # ── Repliz ────────────────────────────────────
    repliz_base_url: str = "https://api.repliz.com"
    repliz_access_key: str = ""
    repliz_secret_key: str = ""

    # ── 9Router (primary AI, OpenAI-compatible) ───
    # When nine_router_base_url is set, captions/news route through 9Router first
    # and fall back to Gemini→Groq below. Leave blank to disable and use Gemini.
    nine_router_base_url: str = ""          # e.g. http://109.123.232.184:20128/v1
    nine_router_api_key: str = ""           # copy from 9Router dashboard
    nine_router_model: str = "auto"   # 9Router auto-picks the model/provider
    # Vision model for classifying IG post images (must be multimodal). Direct
    # Gemini API keys don't work here → route through 9Router.
    # Verified against real photos (see design_images._vision_datauri for the
    # matching downscale fix that keeps requests under the router's size
    # limit): "ag/claude-*" models silently ignore the image ("no photo
    # attached"); "ag/gemini-3.1-flash-image" hallucinates a description
    # instead of reading the actual photo; plain "ag/gemini-3-flash" replies
    # empty. "ag/gemini-3.5-flash-low" used to be the reliable pick, but as of
    # 2026-09-02 the provider retired it — every call now hangs ~49s before
    # timing out instead of failing fast, which silently multiplied into
    # multi-hour gallery-download/render stalls before being found (see
    # design_images._VISION_MODEL_FALLBACKS for the other models confirmed
    # broken the same way). "ag/gemini-3.8-flash-low" is the current
    # equivalent-tier replacement, confirmed working directly against a real
    # photo the same day (~2.5s).
    nine_router_vision_model: str = "FlashFast"   # owner rule 2026-10-17: FlashFast combo = gemini-3.8-flash

    # ── STB Copywriter (Mode 2 pilot) ─────────────
    stb_copywriter_base_url: str = ""
    stb_copywriter_api_key: SecretStr = SecretStr("")

    # ── AI Providers (fallback) ───────────────────
    gemini_api_key: str = ""
    groq_api_key: str = ""
    # 2.0-flash free-tier quota was cut to 0 (429 "limit: 0") — 2.5-flash still has free quota
    gemini_model: str = "gemini-2.5-flash"
    # llama-3.3-70b-versatile was retired from Groq's lineup (calls started
    # 404ing with "model does not exist") — gpt-oss-120b is Groq's current
    # largest general-purpose text model.
    groq_model: str = "openai/gpt-oss-120b"

    # ── Gallery image fetch (via 9Router web-fetch or host Getty browser) ──
    # Optional private host service (e.g. http://172.17.0.1:8118) for Getty
    # search/detail pages when jina-reader is blocked. Uses local non-proxied
    # HTTP (180s read / 5s connect, trust_env=False) and enables demand-limited
    # scheduled sweeps + 2s Getty CDN download pacing. Leave blank for legacy
    # 9Router/jina-reader fetches.
    gallery_getty_browser_url: str = ""
    gallery_getty_browser_token: str = ""
    # jina-reader gets past bot-walls that block plain HTTP. The template's
    # {query} is URL-encoded from the keyword; {page} is 1-based.
    gallery_fetch_provider: str = "jina-reader"
    gallery_search_url_template: str = (
        "https://www.gettyimages.com/search/2/image?family=editorial&phrase={query}&sort=newest&page={page}"
    )
    # Second source tried only when a topic search (design_images.fetch_topic_datauri)
    # finds nothing on Getty — covers stories with no matching editorial stock photo.
    gallery_search_url_template_google: str = "https://www.google.com/search?q={query}&tbm=isch"
    # Mode 5 (Pinterest content): AI-keyword search results, single fetch —
    # Pinterest search is infinite-scroll, no {page} param.
    pinterest_search_url_template: str = "https://www.pinterest.com/search/pins/?q={query}"
    # Raised 2026-08-17 (was 10): the early-stop-on-consecutive-dupes logic
    # already keeps a caught-up keyword cheap, so the ceiling mainly matters
    # for an actively-newsworthy keyword catching up toward the higher
    # active-image target — a shallow cap was cutting that reach short.
    gallery_max_pages: int = 20
    # Upscale small gallery images (e.g. Getty 612px comps) via FSRCNN x2 + sharpen.
    # FSRCNN is ~0.9s/img on CPU (EDSR is ~80x heavier). Default model in
    # app/sr_models/FSRCNN_x2.pb; see services/upscaler.py to swap to EDSR.
    gallery_upscale_enabled: bool = True
    # HQ upscale (opt-in): UltraSharpV2 (whole image) + GFPGAN (faces) via
    # onnxruntime — detailed bikes/gear/faces, CPU-only, SLOW (~30s–2min/img).
    # Applied at gallery-download time only. Needs ~2–3 GB free RAM; models are
    # downloaded on first use. Overrides gallery_upscale_enabled when true.
    hq_upscale_enabled: bool = False
    # Stop paginating after this many consecutive already-downloaded images.
    # Results are newest-first, so a run of duplicates means everything after is
    # older and already downloaded too. Set 0 to disable this early-stop.
    gallery_stop_after_consecutive_dupes: int = 20
    # Second gallery source, fetched in the same download_images call as Getty (owner 2026-10-31).
    # {query} = URL-encoded keyword; {min_ts}/{max_ts} = unix seconds of the taken-date window
    # (yesterday 00:00 WIB .. today 23:59:59 WIB); {page} is 1-based.
    gallery_flickr_enabled: bool = True
    gallery_flickr_search_url_template: str = (
        "https://www.flickr.com/search/?text={query}&min_taken_date={min_ts}&max_taken_date={max_ts}&page={page}"
    )
    gallery_flickr_max_pages: int = 2

    # ── Gallery Labeler (external provider for backfill) ──
    labeler_base_url: str = ""
    labeler_api_key: str = ""
    labeler_model: str = ""

    # ── Editorial AI gate (opt-in per fanpage, via 9Router web-fetch) ──
    # A general web-results search (NOT image search) used to ground the
    # fact-check pass in app/services/editorial_gate.py — plain Google results
    # give title/snippet/URL text for jina-reader to render as markdown.
    editorial_factcheck_search_url_template: str = "https://www.google.com/search?q={query}"

    # ── AI Failover ───────────────────────────────
    ai_fallback_after_failures: int = 3
    ai_fallback_reset_after_minutes: int = 15

    # ── IG Viewer ─────────────────────────────────
    # Playwright context timezone — must match the VPS host TZ (Asia/Jakarta) so
    # Cloudflare's in-page fingerprint check issues its token and postsV2 returns 200.
    ig_viewer_timezone: str = "Asia/Jakarta"

    # ── Crawl ─────────────────────────────────────
    crawl_interval_minutes: int = 10
    crawl_sleep_start_wib: int = 5   # 05:00 WIB — UK sleeping (BST 23:00)
    crawl_sleep_end_wib: int = 13    # 13:00 WIB — UK waking up (BST 07:00)
    max_post_age_days: int = 2       # Skip IG posts older than this many days

    # Optional radar-specific sleep window overrides. DB settings take
    # precedence; unset values leave radar crawling active all day.
    radar_sleep_start_wib: Optional[int] = None
    radar_sleep_end_wib: Optional[int] = None

    # ── YouTube (Mode 7) ──────────────────────────
    # Residential proxy (e.g. socks5://user:pass@host:port) used automatically
    # only when YouTube bot-blocks a direct request and Settings.youtube_proxy is unset.
    youtube_fallback_proxy: str = ""

    # ── Design renderer (Phase 2D) ────────────────
    renderer_url: str = "http://renderer:3001"

    # ── Notifications ─────────────────────────────
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # ── Phone Runner ──────────────────────────────
    phone_video_max_seconds: int = 90

    # ── Environment ───────────────────────────────
    app_env: str = "development"
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
