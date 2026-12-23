# Deep Dive D4: Content Sources + AI Copy (Modes 1, 2, 4, 5, 6, 7 + Gallery)

Refreshed 2026-11-10 at main 8bc0f82.


Comprehensive architecture and implementation map covering content discovery, deduplication, pacing/quota math, copy generation prompts, model fallbacks, breaking-news fast track, event-aware gallery throttling, and content skip gates across backend tasks and services.

---

## 1. Cross-Cutting AI Infrastructure & Model Fallbacks

### 1.1 9Router Resolution & Model Health
- **Config Resolution** (`backend/app/services/nine_router.py:_resolve`): fetches DB `Settings` (id=1) columns `nine_router_base_url`, `nine_router_model`, `nine_router_api_key_encrypted` (decrypted via `app.services.encryption.decrypt`), and `nine_router_discussion_model` (default `"FlashFast"`). DB settings override env vars with 30-second memory cache TTL.
- **Health Tracking** (`backend/app/services/model_health.py:32`): Status stored in Redis hash `model_health` with 26-hour TTL (`model_health.py:33`). Probes models sequentially with 0.5s pause (`model_health.py:35`). Hard rules:
  1. Never probe or store `cx/*` IDs (`model_health.py:128, 174`).
  2. Fetches live `/v1/models` (`model_health.py:69`); configured IDs not on live list immediately marked `dead("not listed")` without HTTP probe (`model_health.py:179`).
  3. `is_dead(model)` (`model_health.py:190`) is fail-open: returns `False` on any Redis error so fallback chain is not silently starved.

### 1.1a agy-gateway (Antigravity CLI first)
- Sits on the VPS host (`172.17.0.1:8097`) in front of 9Router; Settings points `nine_router_base_url` at it so callers are unchanged.
- Eligible text/vision `POST /v1/chat/completions` calls run `agy -p` first (`gemini-4-hydrogen-low`) and fall back to 9Router on refusal, cooldown, or error.
- `news_copywriter.py` sends `X-Agy-Bypass: 1` so news and discussion copy stay on Codex/9Router; when the Mode 2 STB pilot falls back past Codex, `ai_caption.py:call_agy_only` probes `GET /status` (`agy_only_supported: true`, `follow_redirects=False`, `trust_env=False`) and sends `X-Agy-Only: 1` (requiring a non-empty `agy/` response model suffix) as a single strict AGY attempt before immediate emergency fallback. Host-managed `agy-gateway` rolls out ahead of Studio; against an older gateway that omits `agy_only_supported`, Studio skips the AGY chat POST and uses the emergency path directly.
- See [runbooks/agy-gateway.md](../runbooks/agy-gateway.md) for routing, anti-ban pacing, accounts, and troubleshooting.

### 1.2 Multi-Tier AI Provider & Fallback Chains

- **Mode 2 opt-in STB copywriter (`stb_copywriter`)**: The same endpoint also serves the Pinterest options `pinterest_chatgpt_identify` (with a photo) and `pinterest_long_article`, section 5. Dedicated exception for Mode 2 news copywriting only (`news_copy` and `news_copy_retry` contexts inside `news_copywriter._generate_news_with_fallback`, and only when `force_provider is None`). Disabled when `stb_copywriter_base_url` / `stb_copywriter_api_key` are unset (`get_stb_copywriter_endpoint()` returns `None`), preserving the pre-existing optional `gptcli` → `_generate_with_fallback` chain. In production, the STB route must stay on a private network path reachable only by the Studio worker with its own dedicated credential (never exposed publicly). When opted in, `_generate_news_with_fallback` calls `release_read_tx` before network I/O, sends one OpenAI-compatible text request with model `auto` via `generate_stb_copy`, and runs `parse_fn`. Success logs `AICopyEvent` (`context` suffixed `_stb`, `models_tried=["stb:auto"]`, `final_provider="stb"`) and returns `provider=None` so `PublishJob.ai_provider_used` stays on the legacy enum. On STB misconfiguration (after both settings are set), transport/HTTP errors (`StbCopywriterUnavailable`), or invalid parsed output, it logs the sanitized `_stb` fallback event and enters `_generate_stb_pilot_fallback` (skipping `gptcli`): (1) one non-retrying 9Router Codex attempt (`call_router_model(prompt, CODEX_FALLBACK_MODEL, bypass_agy=True)`), returning `provider="router"` and logging `final_provider="codex"` (`outcome="success"`); (2) on Codex transport or parse failure, strictly one AGY-only attempt (`ai_caption.call_agy_only`, probing `GET /status` for `agy_only_supported: true` with `follow_redirects=False`/`trust_env=False` and posting `cfg.model` with `X-Agy-Only: 1` and `max_retries=0`, verifying `model.startswith("agy/")`), returning `provider="router"` and logging `final_provider="agy"` (`outcome="recovered"`); (3) on any missing, resting, busy, failed, or invalid AGY result (including unadvertised capability or bad JSON), without recording a terminal loss event or throwing, it immediately invokes `_generate_with_fallback(..., skip_codex=True)`, which keeps `bypass_agy=True`, filters all `cx/*` candidates before the dead-model safety net and in the explicit parse-recovery list, and retains other 9Router routes plus Gemini → Groq failover (existing task retry still applies only if all emergency providers also fail). All other modes (Mode 4, editorial gate, dedup, Pro Poster briefs, vision, rendering) and `force_provider` callers keep their existing paths.
- **Mode 2 secondary ChatGPT**: Settings → AI → News Copywriter can opt in a dedicated gpt serve endpoint, encrypted token and matching secondary browser profile. `news_copy_thread` resolves a single configured Mode 2 gallery niche and shares that niche's conversation across brands. The service reuses the tab until ChatGPT Web displays the conversation limit. Missing or ambiguous niches, disabled settings, provider failures, malformed output and account mismatches use the existing copy chain. `ai_copy_events` logs the engine as `gptcli` under `news_copy_chatgpt` or `news_copy_retry_chatgpt`. The legacy publish-job provider enum continues to describe the 9Router/Gemini/Groq chain.
- **ChatGPT news-copy concurrency (2026-12-09)**: `gptcli_client._text_inflight_guard` allows one news-copy text job per profile (Redis `gptcli:text_inflight:<profile>`, kept on `chatgpt_unreachable`). A second job gets `chatgpt_inflight`; `news_copywriter._generate_news_with_fallback` then waits for the slot (`wait_for_text_slot`, up to 150 s) and tries ChatGPT exactly once more before the 9Router chain. A `chatgpt_sleeping` answer is cached in `gptcli:news_sleeping_until:<profile>` (Retry-After clamped to 300–10800 s, default 900 s), so later jobs skip ChatGPT at once. Serve-side 429 keeps the kind `chatgpt_busy`.
- **Short DB transactions around slow calls**: `app.database.release_read_tx(db)` commits a session that only holds a read transaction (no new/dirty/deleted objects) before browser, AI or HTTP calls. Long idle-in-transaction sessions blocked migrations (LockNotAvailable) in production.
- **Model cooldown**: `model_health.note_failure(model, exc)` sets `ai:model_cooldown:<model>` for 900 s on account errors or dead/unavailable classifications; `is_dead` checks it first. `cx/*` models are never cooled down.
- **Caption Generation Fallback** (`backend/app/services/ai_caption.py:330`):
   1. **Primary 9Router** (`ai_caption.py:_call_router`) uses a 75 s timeout, temperature 0.7, `max_tokens=8192`, and `max_retries=0`. It tries the preferred model, the configured default, and then `ROUTER_MODEL_FALLBACKS` in order. The list contains `FlashFast`, `ag/gemini-3.8-flash-medium`, `ag/gemini-3.8-flash-low`, `ag/gemini-3.8-flash-high`, and `cx/gpt-6-luna`. Empty replies trigger fallback. Effective IDs are deduplicated. When `skip_codex=True` (used by the Mode 2 STB emergency fallback), `cx/*` models are filtered out before health filtering and in `_generate_with_fallback`'s explicit parse-recovery list. Health filtering skips known-dead models and restores the filtered chain if empty.
  2. **Failover to Gemini**: (`_call_gemini`, `ai_caption.py:281`) using `settings.gemini_model`. Consecutive errors increment Redis key `ai:gemini_consecutive_failures` (`ai_caption.py:70`).
  3. **Failover to Groq**: If consecutive Gemini failures $\ge$ `settings.ai_fallback_after_failures`, sets Redis key `ai:switched_to_groq_until` with TTL `ai_fallback_reset_after_minutes * 60` (`ai_caption.py:84`). Groq uses `settings.groq_model` (gpt-oss-120b) with `max_tokens=5000` (`ai_caption.py:318`) to allow hidden reasoning budget while staying below 8000 TPM limit.
- **JSON Recovery Engine** (`backend/app/services/news_copywriter.py:549` `_generate_with_fallback`):
  - Reasoning models (e.g., My-Combo) can return HTTP 200 with truncated JSON because hidden chain-of-thought exhausts tokens. This is a parse failure, not transport failure.
  - Recovery sequence:
    1. If provider was Groq and output fails to parse: retries once via Gemini (`news_copywriter.py:623`).
    2. If provider was 9Router and output fails to parse: iterates through live `ROUTER_MODEL_FALLBACKS` (`news_copywriter.py:657`).
    3. If all 9Router fallbacks fail to produce parseable JSON: retries once via Gemini (`news_copywriter.py:676`).
  - Logs every attempt to `AICopyEvent` table via `log_ai_copy_event` (`ai_caption.py:23`) with latency, models tried, and outcome (`success`, `recovered`, `failed`).
- Viral Radar reserves the final slot of its three-attempt limit for Luna. YouTube highlight extraction reserves up to one 180 s attempt for Luna within its existing 720 s budget.

---

## 2. Mode 1: Instagram Repost

### 2.1 Discovery & Scraping Pipeline
| Component | Function / Line | Behavior / Gates |
|---|---|---|
| Wave Controller | `backend/app/tasks/crawler.py:84` `crawl_all_sources` | Skips if WIB hour in `[crawl_sleep_start_wib, crawl_sleep_end_wib)` (default 01:00–06:00 WIB; `crawler.py:48-52`). Acquires Redis string lock `ig_crawl:wave` (TTL 1800s, `crawler.py:33, 132`). Enforces `crawl_interval_minutes` (`crawler.py:104-125`). Filters active `IGSource` rows with `_eligible_consumer_exists(IGSource.id)` (`crawler.py:55-81, 136-144`): active `FanpageSource` link to active `TargetFanpage` with `mode1_ig_repost_enabled == True` (Mode 1 + Mode 3 recreate), requiring `project_can_generate()` for ordinary/`NULL`-trigger links and `TargetFanpage.radar_enabled == True` for `viral_only` links. |
| Wave Step Dispatch | `crawler.py:213` `crawl_wave_step` | Processes sources sequentially with 30–90s random delay (`crawler.py:256`). 90-minute wave deadline (`crawler.py:36, 235`). If viewer busy, retries current step after 60s (`crawler.py:241`). `_crawl_source` (`crawler.py:260-282`) rechecks `source.is_active` and `_eligible_consumer_exists(source.id)` (`crawler.py:269-271`) before `_fetch_medias`, skipping unused accounts without modifying source status; `ViewerScrapeError` propagates to `_record_crawl_error` (`crawler.py:193-210`) instead of clearing status or running ingest. |
| Login-free Scraper | `backend/app/services/ig_viewer_scraper.py:fetch_recent_posts`, `fetch_many_recent_posts` | Redis mutex `ig_viewer:browser_lock`, token-checked release, TTL `max(_LOCK_TIMEOUT, _session_deadline(n_users) + 30)`. Patchright/Playwright tiers: GramSnap, AnonyIG, IGStoryViewer; inter-tier jitter 2–5s. When GramSnap and AnonyIG fail on a normal fallback (`only_tiers` unset), `_fetch_for_username` lazily checks `ig_viewer_health.get_tier_deferral_reason("igstoryviewer")` (reading only `ig_viewer:health:igstoryviewer` and `:users`, never `:events`); if `is_unhealthy` holds (`>= 5` consecutive `script`/`blocked` failures across `>= 2` users over `>= 60m` within `6h`) and `last_failure_at` is under 30m old, it skips `igstoryviewer` with a short deferral error and no synthetic Redis event (missing/invalid Redis or elapsed cooldown still retries it, renewing cooldown on failure or restoring use on success; `only_tiers` and `fetch_with_tier` bypass deferral). `_session_watchdog` kills descendant Chrome/Chromium processes on deadline, never the Playwright node driver. `ViewerSessionTimeout` and Celery soft limits propagate rather than becoming ordinary tier errors. Crawler and Radar browser tasks use queue `crawl`. Each tier runs under `TIER_BUDGET_S = 150` (`_call_tier`, `_check_deadline`, `_remaining_ms`; Cloudflare loops are deadline-checked). Tiers parse API JSON in a `requestfinished` listener (never `response`: `Response.json()` has no timeout and a never-finishing body blocked the sync dispatcher for 14 min), only for status 200 + JSON content type, and remove the listener in `finally`. `browser_tmp_cleanup` removes killed sessions' Chrome temp profiles and sweeps profiles older than 3 h. |
| Ingestion & Dedup | `crawler.py:325` `_ingest_mode1_medias` | Fetches 9–15 posts. Dedup: checks `Post.ig_media_id` (`crawler.py:337`). Skips posts older than `max_post_age_days` (`crawler.py:331-347`). Skips videos and reels (`crawler.py:362-363`). Album handling: `media_type == 8`, counts image resources (`crawler.py:353-354`); skips video-only albums (`crawler.py:355-357`). Subsets image URLs by `source.album_image_indices or [1]` (`crawler.py:389`). Creates `Post(status=crawled)`. |
| Cross-Ingest Radar | `crawler.py:283` `_try_radar_ingest` | If account tracked in Radar or linked via `trigger == 'viral_only'`, cross-ingests medias into Radar pipeline (`crawler.py:298-319`). |
| Source Niche & Routing | `ig_sources.py`, `ig_recreate.py` | `ig_sources.niche` assigns niche category; `GET /ig-sources` computes `niche_mismatch` against linked fanpage gallery niches (Motorsport matches F1/MotoGP). Mode 3 IG recreate uses source niche for gallery photo lookup and AI context. Migration `backend/alembic/versions/c80000000037_ig_source_niche.py:upgrade` adds nullable `String(64)` niche and backfills known usernames into F1, MotoGP, Motorsport, UFC, NBA and Sports. |

### 2.2 Image Storage & Fan-Out
- **Image Saver** (`backend/app/tasks/image_saver.py:87` `save_post_images`):
  - SSRF Protection: `download_ig_image` (`image_saver.py:22`) validates URL against Instagram CDN host regex (`is_ig_cdn_url`, `image_saver.py:19`).
  - Limits: max 3 redirects, 2 MB size cap (`image_saver.py:51, 70`).
  - Stores images under `{storage_base_path}/posts/{post_uuid}/{idx}.jpg`.
  - Sets `Post.status = stored`, dispatches `create_fanout_jobs.delay(post_id)` (`image_saver.py:127, 134`).
- **Fan-Out** (`backend/app/tasks/fan_out.py:94` `create_fanout_jobs`):
  - Skips links where `trigger == 'viral_only'` (`fan_out.py:125`).
  - Radar decisions whose fan-out is skipped end `failed`/`skipped_dedup` instead of staying queued.
  - Mode 1 Gate: skips fanpage if `not link.fanpage.mode1_ig_repost_enabled` (`fan_out.py:29`).
  - Idempotency: checks if `PublishJob` already exists for `(post_id, fanpage_id)` (`fan_out.py:37`).
  - Stagger: random 60 to 1500s delay (`_fanpage_stagger`, `fan_out.py:13, 18`) between fanpages sharing the same IG source.
  - Recreate Gate: if `link.ig_recreate_enabled` (or fanpage blanket setting), delegates to Mode 3 (`recreate_post_for_fanpage.apply_async`, `fan_out.py:56`).
  - Otherwise: creates `PublishJob(status=pending_caption)`, dispatches `generate_caption_for_job` with stagger countdown (`fan_out.py:59-81`).
  - **Per-source Minimum Likes** (`fanpage_sources.minimum_likes`, `posts.latest_like_count`, `posts.likes_checked_at`): `crawler._ingest_mode1_medias` saves `IGMedia.like_count` on new and existing posts without extra requests (`ig_viewer_scraper._anonyig_item_to_node` emits `None` when `likeCount` is missing so unknown counts never overwrite known counts). In `fan_out`, non-thresholded links never touch Redis; for thresholded links, `create_fanout_jobs` claims the 26 h Redis `SET NX` key before `fanout_link` (releasing on non-dispatch/error, skipping if already claimed), and `release_liked_posts` sweeps every 10 minutes (up to 5 newest stored posts within 24 h per link, returning without dispatching if Redis cannot grant the lock). `cleanup_old_media` preserves images for 24 h after `crawled_at` when jobs exist while an active thresholded link awaits likes, and deletes `<storage>/posts/<uuid>` media of jobless posts when every active link of the source has `minimum_likes` (and `trigger != 'viral_only'`), `crawled_at` is older than 72 h, and no radar decision or lane still needs it (`_radar_still_watching` False). `radar_dispatch._process_story` enforces `link.minimum_likes` via `_passes_radar_minimum_likes` on both `viral_only` links and niche-branch decisions where an active `FanpageSource` link for `(fanpage_id, post.ig_source_id)` sets `minimum_likes`.

### 2.3 Copywriting & Pacing
- **Prompt Enforcements** (`backend/app/services/ai_caption.py:107` `build_caption_prompt`):
  - Language (`cs.language`), tone (`cs.tone`), max length (`cs.max_length`).
  - Mobile hook rule: *"The FIRST sentence is the hook a reader sees before 'See more' on Facebook mobile: at most 125 characters, concrete and specific (who + what), no generic opener."* (`ai_caption.py:161`).
  - Keywords to include/avoid, hashtag count, CTA text (`ai_caption.py:162-165`).
  - Attribution: `- Attribution: add line "{attribution_template}" at the {attribution_position}` (`ai_caption.py:129`).
  - Verbatim Quote: if `quote_text` provided, prompt enforces exact reproduction inside quotation marks without paraphrasing (`ai_caption.py:143-150`).
- **Publish Pacing** (`backend/app/tasks/ai_generator.py:90` `_gap_since_last_publish`):
  - Auto-publish adds random 120–180s countdown if fanpage has published before (`ai_generator.py:113`).

---

## 3. Mode 2: News / Hot News

### 3.1 Scraping & Ingestion
- **Scheduler** (`backend/app/tasks/news_scraper.py:27` `scrape_all_sources`): Ticks every minute via beat; filters active `NewsSource` rows where `now - last_scraped_at >= scrape_interval_minutes` (`news_scraper.py:38-40`).
- **Fetch Chains & Protocols** (`backend/app/services/news_scraper.py:66` `_fetch_with_fallbacks`):
  1. Direct fetch via Scrapling `Fetcher` (browser TLS impersonation).
  2. Proxy pool fetch via `pick_proxy()` (`news_scraper.py:78`).
  3. Server-side relay pool via `pick_relay()` and `fetch_via_relay()` (`news_scraper.py:88`).
  4. Playwright headless browser fallback for `render_mode == "js"` sources if tiers 1–3 fail (`news_scraper.py:236-238`).
  5. RSS Mode (`render_mode == "rss"`, `news_scraper.py:242`): uses direct HTTP `httpx.get` (bypasses Scrapling to avoid XML tag munging).
- **Robots.txt** (`news_scraper.py:203` `_robots_allowed`): Cached in `_robots_cache` per netloc; respects `RobotFileParser.can_fetch`. Fails open if robots.txt unreachable.
- **Deduplication & Throttling**:
  - Max 10 new articles extracted per run (`_MAX_NEW_ARTICLES_PER_RUN = 10`, `news_scraper.py:22`).
  - Polite crawl delay between article fetches: random 5–15s (`news_scraper.py:19-20, 146`).
  - Dedup: checks `ScrapedArticle.article_url.in_(links)` (`news_scraper.py:137, 180`).
- **Skip Gates & Permanent Failures**:
  - Video Page Detection: `_looks_like_video_page` (`news_scraper.py:134`) detects `.m3u8`, `application/vnd.apple.mpegurl`. Returns `ExtractedArticle(skip_reason="video content...")` (`news_scraper.py:473`).
  - Max Age Gate: Skips articles where `now - published_at > max_age_days` (`news_scraper.py:253`). Missing publish date fails open (`news_scraper.py:250`).
  - Mode 2 Editorial Format Policy (`backend/app/services/news_article_policy.py:mode2_article_skip_reason`, shared save path `backend/app/tasks/news_scraper.py:_save_extracted_articles`): runs for both RSS and selector collectors after validity and `max_age_days` checks, before queueing `copywrite_article.delay`. Excludes viewing/streaming/broadcast guides (`"watch_guide"`, evaluated first) and publisher-operated audience polls/results (`"fan_poll"`). Official F1/MotoGP series voting (`formula1.com`, `motogp.com`, `Driver of the Day`, `Rider of the Race`, official series attribution), sporting governance votes, and ordinary race reports/schedules without viewing guides remain eligible (`None`), while third-party publisher-owned polls stay excluded. Policy exclusions persist via `_save_skipped_article(..., policy_exclusion=True)` as `ScrapedArticle(status=skipped, is_processed=True)` dedup records with title/content/image/publish timestamp preserved (Mode 4 ignores `status`), do not increment `saved`, keep `last_scrape_error` clean, and never call `copywrite_article.delay`.
  - Failure Stubs: If title/content extraction fails and page is NOT a bot challenge (`_looks_like_bot_challenge`, `news_scraper.py:154`), sets `permanent_failure = True` and delegates to `_save_skipped_article` (`ScrapedArticle(status=skipped)`) to halt infinite re-scraping.

### 3.2 Editorial Gate & Copywriting
- **Article concurrency** (`backend/app/tasks/news_copywriter.py:copywrite_article`): Redis `SET NX EX` on `news_copywriter:article:<id>`, TTL `_ARTICLE_LOCK_TTL = 1800`; an occupied lock exits before AI calls. Redis failure lets the task run. The lock is deleted in `finally`; existing `(source_article_id, fanpage_id)` jobs are skipped. `copywrite_article` runs on queue `ai`.
- **Mode 2 policy recheck** (`tasks/news_copywriter.py:copywrite_article`): immediately after the `ArticleStatus.scraped` guard and before `_subscribed_fanpages`, lane reservations, optional editorial gate, `news_dedup`, or AI calls, re-evaluates `mode2_article_skip_reason` (filtering previously scraped backlog rows even when `mode2_editorial_gate_enabled` is disabled). On `"watch_guide"` or `"fan_poll"`, sets `status = ArticleStatus.skipped` and `is_processed = True`, commits once, logs only safe article/source IDs and reason, releases the Redis lock, and exits without retrying or touching existing `PublishJob` rows.
- **Sweep dedupe** (`news_copywriter.py:copywrite_pending_articles`): every 5 minutes, selects up to 20 distinct subscribed scraped articles older than 2 minutes. `copywriter:sweep:<id>` with `SWEEP_REDISPATCH_SECONDS = 1800` prevents repeated dispatch during slow copywriting. Redis errors permit dispatch. Only eligible active projects/subscriptions are considered.
- **Cross-source same-story check** (`backend/app/services/news_dedup.py:recent_story_jobs`, `find_duplicate_job`): after the optional editorial gate, compares each article/fanpage against at most 40 news jobs created on that fanpage in the last `DEDUP_WINDOW_HOURS = 48`, newest first. Failed/skipped jobs and the same article ID are excluded; pending jobs also count. No candidates means no AI call. Otherwise one `generate_caption` call uses the Flash fallback chain to compare meaning across languages. Same event plus same main point is duplicate; another person's reaction or a later development is distinct. A valid duplicate skips that pair without creating a job; AI errors or unusable verdicts let it through. If no generation failed, the article becomes `copywritten`, including editorial/dedup skips.
- **Editorial Gate** (`backend/app/services/editorial_gate.py:123` `evaluate_article`):
  - Opt-in via `TargetFanpage.mode2_editorial_gate_enabled` (`tasks/news_copywriter.py:93`). Fails open on exception (`tasks/news_copywriter.py:107-114`).
  - **One editorial call** (`_judge_post_worthiness`): no fact-check and no web search since 2026-10-31 (owner: the model's knowledge lags the current season and it rejected real news as "fabricated"). The prompt says never to judge whether facts are true; it rejects only off-niche, purely promotional, or empty/garbled articles, and predicts engagement `low`/`medium`/`high`. `EditorialVerdict.fact_check` is always `"off"`.
- **News Copywriting Prompt** (`backend/app/services/news_copywriter.py` `build_news_copy_prompt`, `_generate_news_with_fallback`, `generate_news_copy`):
  - Provider routing (when `force_provider is None`): when STB pilot is configured (`news_copy` / `news_copy_retry` only), follows `STB → 1x Codex (cx/gpt-6-luna, X-Agy-Bypass: 1) → 1x AGY-only (GET /status + X-Agy-Only: 1) → immediate emergency _generate_with_fallback(..., skip_codex=True)`; when STB settings are absent, falls back to opt-in secondary `gptcli` → 9Router/Gemini/Groq chain (`_generate_with_fallback`). Forced-provider and non-Mode-2 calls skip STB and the pilot chain.
  - STB parse recovery runs when the default Mode 2 parser raises. It extracts one complete top-level copy object from surrounding prose or JSON metadata while preserving the decoded text. Missing, malformed, and ambiguous copy follows the standard fallback chain. The worker logs a fixed error category, and the AI event reports `invalid_news_copy`.
  - Classifies into `"news"` vs `"quote"`. Defaults to `"news"` for ~90% of stories; `"quote"` is chosen only when a spoken statement is the headline itself (`news_copywriter.py:203-205`).
  - Red Highlight Syntax: wraps exactly ONE key phrase (2–5 words) in `**double asterisks**` (`news_copywriter.py:166, 175`).
  - Text Fit & Retry: Resolves `titleFitChars` from template (`news_copywriter.py:112`). If generated title exceeds budget, re-prompts model once with explicit correction line (`news_copywriter.py:780-796`).
  - Quote Card Rules: Subtitle restricted strictly to speaker's name; trailing roles/titles stripped via regex (`_clean_quote_subtitle`, `news_copywriter.py:48-54`). `_sync_caption_quote` deterministically forces caption's `🗣️ "..."` line to match title quote verbatim (`news_copywriter.py:60-77`).
- **Breaking News Fast Track**:
  - Detection: Prompt sets `is_breaking: true` for high-impact events (major signings, race results, severe injuries) (`news_copywriter.py:207`).
  - Render Stagger: Normal stagger is 60–1500s; breaking news stagger is 5–90s (`tasks/news_copywriter.py:30-31, 38`).
   - Legacy publisher bypass (`backend/app/tasks/publisher.py:_next_schedule_at`): `breaking=True` skips daily caps/day-hopping, respects sleep, and draws a triangular 5–10 min gap (mode 7 min). Ledger scheduling uses destination slot/quota rules; event-window news has its own immediate path. See [publishing.md §4](publishing.md#4-slot-computation--scheduling-engine).

---

## 4. Mode 4: Discussion & Hot Take Cards

### 4.1 Queue Architecture & Pacing Math
- **Staging Model**: Topics become `DiscussionContentIdea(status="pending")` (`backend/app/tasks/discussion.py:493`).
- **Active Hours**: WIB 08:00 to 22:00 (`_WINDOW_START_HOUR = 8`, `_WINDOW_END_HOUR = 22`, `discussion.py:58-59`). Outside this window, beat task exits immediately (`discussion.py:617`).
- **Paced Quota Math** (`discussion.py:78` `_target_by_now`):
  $$\text{target} = \begin{cases} 0 & \text{if } h < 8 \\ \text{quota} & \text{if } h \ge 22 \\ \min\left(\text{quota}, \left\lceil \text{quota} \times \frac{h - 8}{22 - 8} + 0.0001 \right\rceil\right) & \text{otherwise} \end{cases}$$
- **Top-Up Threshold**: `_MIN_QUEUE_SIZE = 3` (`discussion.py:427`). If pending ideas < 3, calls `_topup_queue` (`discussion.py:455`).

### 4.2 Sourcing Logic & Dual Fact-Check
- **Sources (`discussion_topic_mode`)**:
  1. `"news"`: Freshest scraped article from last 3 days (`_NEWS_FRESH_DAYS = 3`, `discussion.py:63`) not already having a `PublishJob` on this fanpage (`_pick_news_article`, `discussion.py:92`).
  2. `"evergreen"`: LRU active `DiscussionTopic` seed (`_pick_evergreen_topic`, `discussion.py:124`).
  3. `"both"`: Tries AI general knowledge first (`_generate_general_topic`, `discussion.py:357`). If dual fact-check fails 2 attempts, falls back to news, then evergreen seed (`discussion.py:466-484`).
- **General Topic Grounding & Dual Fact-Check**:
  - Prompt Grounding: Prompt receives recent headlines from past 60 days (`_recent_headlines`, `discussion.py:264`) and history of questions to prevent repeats:
    - Avoids subjects used in last 14 days (`_recent_discussion_subjects`, `discussion.py:136`).
    - Avoids question angles used in last 7 days (`_recent_discussion_questions`, `discussion.py:190`).
    - Avoids all questions already posted today (`_todays_discussion_questions`, `discussion.py:221`).
  - Layer 1 Grounding: `_grounding_headlines_for_claim` (`discussion.py:288`) queries all articles in DB across all fanpages matching extracted names and outcome keywords (`"champion"`, `"wins the"`, etc.).
  - Layer 2 Model Check: Calls `factcheck_discussion_claim` via primary router model (`discussion.py:391`).
  - Layer 3 Cross-Check: Calls `factcheck_discussion_claim` forced to Groq (`discussion.py:402`). Both providers must validate claim as `valid`.
- **Copy Constraints** (`backend/app/services/news_copywriter.py:266, 300`):
  - Uses `NineRouterConfig.discussion_model` (default and prod: "FlashFast" since 2026-10-17).
  - Max question length: 90 characters (`_DISCUSSION_MAX_QUESTION_CHARS`, `news_copywriter.py:266`).
  - `discussion_label_mode`: `"discussion"` forces yes/no question ending in `?`; `"hot_take"` forces punchy declarative claim (`news_copywriter.py:308-313`).
- **Consumption**: `_consume_one` (`discussion.py:518`) pops oldest pending idea (FIFO). Resolves discussion template. Creates `PublishJob(content_type=discussion, status=pending_design)`. In auto mode, schedules `render_discussion` with 5–90s countdown (`discussion.py:597`).

---

## 5. Mode 5: Pinterest Content

### 5.1 Staging Queue & Catch-Up Loop
- **Active Hours**: WIB 08:00 to 22:00 (`_WINDOW_START_HOUR = 8`, `_WINDOW_END_HOUR = 22`, `backend/app/tasks/pinterest.py:33-34`).
- **Queue Limits**: `_MIN_QUEUE_SIZE = 5`, `_TOPUP_BATCH = 6` (`pinterest.py:49-50`).
- **Catch-Up Loop** (`pinterest.py:264-270`):
  - If previous ticks produced 0 surviving ideas, fanpage falls behind paced `_target_by_now`.
  - While loop consumes up to `_MAX_CATCHUP_PER_TICK = 3` ideas in a single tick to recover pacing without bursting (`pinterest.py:67, 264`).

### 5.2 Sourcing, Vision Verification & Skip Gates
- **Compact Grid Request & Fallback** (`backend/app/services/image_downloader.py:PINTEREST_GRID_FORMAT`, `_fetch_pinterest_grid_compact`, `_parse_pinterest_grid_pins`, `_fetch_pinterest_grid_pins`, `_9router_fetch`):
  - On a grid cache miss (`fetch_board_pins`, `search_pinterest_candidates`), when `settings.gallery_fetch_provider == "jina-reader"`, requests `PINTEREST_GRID_FORMAT` (`"pinterest-image-grid"`) first via `_9router_fetch(url, context="pinterest_board", response_format=PINTEREST_GRID_FORMAT, provider="jina-reader")`. `_9router_fetch` treats `PINTEREST_GRID_FORMAT` as compact (30,000-token guard, outage classification) without adding it to `facebook_photo_compact.COMPACT_FORMATS`.
  - Falls back at most once to `_9router_fetch_markdown(url, context="pinterest_board")` only when `_9router_fetch` raises `WebFetchUnavailable` containing `"web_fetch_unsupported_format"`, raises `httpx.HTTPStatusError` with status `400` or `422`, or succeeds with 0 parsed pins; existing empty and bot-challenge rules apply to that plain markdown fallback. All other errors (`402` `WebFetchBalanceUnavailable`, `401`, `403`, `429`, `5xx`, timeouts) propagate with no second request and nothing cached.
  - Non-`jina-reader` providers skip the compact request and use `_9router_fetch_markdown` directly. `fetch_profile_boards` and `fetch_pin` are unchanged.
  - **Avatar Filter** (`_is_pinterest_avatar_url`): `_parse_pinterest_grid_pins` ignores `i.pinimg.com` URLs containing a square avatar size path segment matching `^\d+x\d+(_RS)?$` (e.g., `30x30`, `60x60`, `75x75_RS`, `140x140_RS`) before `_upgrade_pin_image_url`.
- **Parsed Link Cache** (`backend/app/services/image_downloader.py:_pinterest_cache_get`, `_pinterest_cache_set`, `fetch_profile_boards`, `fetch_board_pins`, `search_pinterest_candidates`, `fetch_pin`):
  - Caches only parsed JSON results (never raw HTML/markdown or photo bytes) in Redis via `_redis()`, keyed as `pinterest:parsed:v1:<kind>:<sha256(v1:kind:exact_url)>` for kinds `profile`, `board`, `search`, and `pin`.
  - TTLs: 24 h (`86400` s) for positive curated results (`profile`, `board`, `pin`), 6 h (`21600` s) for positive AI search results (`search`), and 15 min (`900` s) for valid empty results (`[]` / `None`).
  - Thrown upstream errors, bot-challenge pages (`_looks_like_pinterest_bot_challenge`), and blank (`""`/whitespace-only) plain markdown responses across `fetch_profile_boards`, `_fetch_pinterest_grid_pins`, and `fetch_pin` are never cached; Redis unavailability/errors or corrupt cached JSON fall back cleanly to normal upstream fetching.
  - Grid/search fetchers (`fetch_board_pins`, `search_pinterest_candidates`) parse and cache up to 100 unique `PinCandidate` items before slicing to the caller's `limit` (default `10`).
- **Candidate Sourcing, 24 h Rejection Memory & Sweep Attempts** (`backend/app/services/pinterest_source.py:collect_new_candidates`, `build_idea_from_candidate`, `backend/app/tasks/pinterest.py:_topup_queue`):
  - Dedup: verifies image URL (`_dedup_key`) is not in `GalleryImage` where `source_engine == "pinterest"`, nor in the optional sweep-scoped `attempted` set (`pinterest_source.py`), nor marked rejected in Redis for that fanpage (`pinterest:rejected:v1:<fanpage_id>:<sha256(_dedup_key(image_url))>`, checked with one `MGET` per candidate list across all four paths: `search`, `board`, `profile`, `pin`; missing/failing Redis fails open). `_topup_queue` maintains an in-memory `attempted` set per sweep so failed candidates do not block remaining stock across its `attempts < 3` retries, with no cross-tick penalty on the next beat tick.
  - **24 h Rejection Memory & Transient AI Failure Guard** (`services/ai_doubt.py`): `build_idea_from_candidate` runs its vision gates inside `ai_doubt.track()` and `_reject()` writes `pinterest:rejected:v1:<fanpage_id>:<sha256(_dedup_key(image_url))>` = `"1"` (`ex=86400`) via `image_downloader._redis()` only when `not doubt.failed` and `not vision_breaker.is_open()`. `photo_orientation.upright_turn`, `design_images` (`vision_has_watermark`, `vision_check_photo_quality`, `vision_check_pin_description`, `vision_identify_pin_subject`), and `pinterest_identify.identify_twice` (`len(opinions) < 2`) call `ai_doubt.note_failure()` on unhandled exceptions, missing JSON, non-boolean watermark answers, or insufficient provider replies so transient AI/network/rate-limit errors still skip the post without poisoning the 24 h memory (while genuine negative answers still store it). Not written for download failures, unhandled exceptions, `IntegrityError`, or Redis errors.
  - AI Keyword Path: `generate_pinterest_search_keyword` (`news_copywriter.py`) generates search term steering by `pinterest_custom_prompt`, avoiding last 12 used topics (`_recent_pinterest_topics`, `pinterest_source.py`). Fetches up to 100 parsed search results via `search_pinterest_candidates` before filtering unseen candidates and slicing to `limit`.
  - Curated Path: `_try_curated` iterates active `PinterestSource` rows in LRU order (`last_used_at` nulls first, `id` asc), checking at most `_CURATED_SOURCES_PER_CALL = 3` sources per call, updating `last_used_at`/`times_used` and committing each inspected source, and returning as soon as one yields unseen/unrejected candidates across pins, boards (up to 100 parsed pins before filtering unseen and slicing to `limit`), or profile boards (preserving order, max 3 boards at caller, breaking early only when unseen eligible count reaches `limit` rather than raw count). Exceptions log and return `[]` immediately without trying further sources. `"both"` tries `ai_keyword` first and falls back to `curated` when empty.
- **Where it runs**: `generate_pinterest_content` goes to the `gallery` queue (downloads plus several vision calls per pin). `render_pinterest` uses the default queue, or `visual` when the brand has `pinterest_ai_restore` (`design_renderer.pinterest_queue`).
- **Not gallery photos** (owner 2026-12-19): pins are stored as `GalleryImage` rows with `source_engine="pinterest"` only for the post and dedup. `gallery_filters.not_pinterest()` keeps them out of the Gallery page and out of every photo pool; a new pool query must use it too.
- **Upright check (always on)** (`services/photo_orientation.py:make_upright`): pins are often landscape photos turned sideways. One vision call sees all four rotations and picks the upright one (21/21 on our own photos); the file is rewritten before any other check. Undecided = pin skipped.
- **Per-brand options** (migration `c80000000072`, Pinterest tab):
  - `pinterest_chatgpt_identify` (`services/pinterest_identify.py:identify_twice`): two models name the photo separately, taken from `services/chatgpt_chain.py:answers` (owner's order: ChatGPT on the STB box, agy, Codex via 9Router); only what both say becomes the caption claim, a contradiction or fewer than two answers skips the pin. Title and description are built in code from the agreed fields (`claim_texts`); a model asked to word them added a car and year the two had disagreed about. Do not let the second model merely confirm the first: it agreed with two different wrong answers for one photo.
  - `pinterest_ai_restore` (`services/photo_restore.py`): one Codex edit (never the ChatGPT route, it has a fixed 4:5 size) makes the photo clearer with the same frame and vintage look. Checks shape, coarse light pattern and face identity; on any doubt the original photo is posted.
  - `pinterest_long_article` (`services/pinterest_article.py`): 120 to 170 words (2-3 paragraphs, opens with the story; sentences that describe the photo, like 'X is pictured with Y', are removed) from English Wikipedia notes, same model order; sentences with a number that is not in the notes are removed; no notes or under 80 words = short caption. Platforms where it does not fit get the short caption (`social_delivery_dispatch._short_pinterest_caption`).
  - The last two only apply when the photo is posted without a template (`design_renderer._post_pinterest_photo`), which needs no template to exist.
- **Vision Quality & Fact-Check Gates** (`pinterest_source.py:164` `build_idea_from_candidate`):
  1. Resolution: downloads image, validates min size (400, 400) (`pinterest_source.py:20, 184`).
  2. Pixel Math Quality: `_is_low_quality_photo` rejects blurry/low-res images (`pinterest_source.py:199`).
  3. Watermark Gate: `vision_has_watermark` rejects overlays/stamps (`pinterest_source.py:202`).
  4. Vision Quality: `vision_check_photo_quality` evaluates lighting/clarity (`pinterest_source.py:205`).
  5. Description / Subject Verification: `vision_check_pin_description` checks pin text against image; if no pin description, `vision_identify_pin_subject` identifies subject (`pinterest_source.py:211-217`). If unidentifiable, candidate rejected and file unlinked (`pinterest_source.py:196, 219`).
  6. Stores image as `GalleryImage(source_engine="pinterest")` and stages `PinterestContentIdea(status="pending")` (`pinterest_source.py:221-243`).

### 5.3 Classification & Consume
- **Template Classification** (`backend/app/services/pinterest_classifier.py:25` `classify_pinterest_content`):
  - Classifies title into `"quote"` vs `"news"`.
  - Guard against combat-sports/motorsport nicknames: `_has_real_quote` (`pinterest_classifier.py:10`) requires quoted span $\ge$ 4 words. Names like `Anderson "The Spider" Silva` are classified as `"news"`, preventing giant decorative quote marks around person names (`pinterest_classifier.py:32-50`).
- **Hashtag Injection** (`backend/app/services/news_copywriter.py:883` `generate_pinterest_hashtags`):
  - Mode 5 description serves as Facebook caption. At consume time, AI generates exactly `cs.hashtag_count` hashtags; the brand's Must Include entries that start with # are always added after them (`fanpage_caption.caption_hashtags`, case-insensitive duplicates dropped), then the line is appended to the caption (`tasks/pinterest.py:_consume_one`).

---

## 6. Mode 6: Facebook Photo Recreate

### 6.1 Sourcing & Image Scraping
- **Direct first (owner 2026-12-24)**: `services/facebook_direct_fetch.py` reads `/photos` grids and `/posts/<id>` pages without Jina using `curl_cffi` Chrome impersonation (`impersonate="chrome"`, fresh cookie-less `Session` per request, `trust_env=False`, no proxy, never the STB proxy). Egress rotation: requests go round-robin over the VPS IP (`vps`) and the owner-managed Cloudflare relays listed in env `FACEBOOK_DIRECT_RELAYS` (comma-separated https base URLs, the same relays 9Router uses for Jina; named `relay0`, `relay1`, ... in env order). A relay request is `GET <relay_url>` with `x-relay-target: https://www.facebook.com` and `x-relay-path: <path>?<query>` (`_relay_get`, `allow_redirects=False`), so Facebook sees the relay's IP. Relay URLs are secret-like and never logged; logs name only the egress. Each egress has its own 4–10 s pacing and its own escalating pauses after real blocks only (non-200, login/checkpoint/recover redirect or off-domain redirect on `vps`, a relay page with `id="login_form"` but no `viewer_image`/`reaction_count`, block page, transport error, or empty grid; a post that parses to nothing or an oversized body does not count). Three blocks in a row pause that egress only for 2 / 5 / 10 / 15 min (escalating by level, reset to 0 after a clean parse hit); `record_parse_hit`/`record_parse_miss` apply to the egress of the calling thread's last successful fetch. When every egress is paused, `fetch_facebook_html` returns None and the compact Jina path covers. Env `FACEBOOK_DIRECT_FETCH=0` turns it off; tests set it off by default.
- **Public Grid Fetcher** (`backend/app/services/facebook_photo_source.py:fetch_photo_candidates`):
  - Requests public `/photos` grids via 9Router `jina-reader` using compact format `facebook-compact-grid` (`backend/app/services/facebook_photo_compact.py:decode_compact_grid_html`), never falling back to raw full HTML. `_photos_url` accepts page usernames, `profile.php?id=...` and `/people/<name>/<id>` URLs. Empty or unusable compact grids (including HTTP `422` login-wall replies) are retried up to five times with a fresh `_cb` query parameter (`60 s` fetch timeout per attempt, exceeding 9Router's `45 s` compact transport timeout).
  - Reads only photo entries in the embedded `TimelineAppCollectionPhotosRenderer` JSON payload. That excludes profile and cover photos while allowing portrait and landscape posts at their original aspect ratios.
  - Downloads Facebook's signed `viewer_image.uri` verbatim. Grid thumbnails apply a crop rectangle that survives removal of the thumbnail-size parameter. Missing or explicitly cropped viewer images are skipped.
  - Dedup: `_seen_fbids` / `_record_seen` store `GalleryImage.keyword = facebook_photo:<fanpage_id>:<fbid>` for accepted and permanent rejects. Legacy `facebook_photo:<fbid>` markers still block every fanpage. Marker rows stay `is_deleted=True`, `is_used=True`, outside gallery photo selection. Seen IDs are filtered before the candidate limit.
  - Download: Bypasses the standard `classify_and_gate_image` because Mode 6 accepts graphics with text. When the downloaded dimensions differ from the viewer metadata, the temporary file is removed and the photo remains unseen for retry.
  - **Compact Envelope, 30,000-Token Budget & 9Router Bundle** (`backend/app/services/facebook_photo_compact.py`, `backend/app/services/image_downloader.py:_9router_fetch`):
    - Both `facebook-compact-grid` and `facebook-compact-post` require a single `<pre id="studio-compact-reader-result">` JSON envelope (`<= 512 * 1024` chars, no `"error"` key, validated schema/URLs) and fail closed (`""`) on raw HTML or malformed envelopes, with no full HTML fallback.
    - `_9router_fetch` logs actual non-negative integer `usage.tokens` for compact requests alongside `context` and `provider` only (never URLs, keys, or payloads) and raises `RuntimeError` if reported tokens exceed `30,000`.
    - On the 9Router host, the compact Jina bundle lives under `/opt/9router-local-fixes/jina-compact` (`patch_router.py`, `compact_jina.cjs`, `compact_reader.js`, `patch_autoupdater.py`), with `patch_autoupdater.py` re-applying the `route.js` compact patch and verifying `node --check` on staged auto-updates before live swap. The Hermes watchdog (`/root/.hermes/scripts/jina_pool_watchdog.py`, scheduled every 5 minutes via Hermes cron `jina-pool-watchdog`) prunes exhausted `jina-reader` keys (`errorCode == 402` with `InsufficientBalanceError` and `Account balance not enough`) and alerts when active keys drop to `<= 5`.
  - **Per-Source Minimum Likes & Engagement Selection** (`backend/app/services/facebook_photo_engagement.py`, `backend/app/tasks/facebook_photo.py:_topup_queue`, `backend/app/services/facebook_photo_source.py:build_idea_from_candidate`):
    - Each `FacebookPhotoSource` has a nullable `minimum_likes` threshold (`1..10_000_000` via API, or `None` to disable). When `None`, `_topup_queue` skips engagement lookups and evaluates candidates in grid order with the legacy builder signature.
    - When `minimum_likes` is set, every unseen grid photo is remembered in `facebook_photo_watches` (migration `c80000000073`, `services/facebook_photo_watch.py`) and checked **until 30 hours after its first check** (owner 2026-12-19), also after newer photos pushed it off the grid: every hour for the first 6 hours, then every 3 hours. Rows are kept after that, so an old photo that is still on the grid never starts again.
    - Limits: 8 checks per source and 600 s per fanpage and tick (one check takes 10 to 40 s); never checked photos go first, then the longest unchecked. All checks of one sweep together stop after 900 s. The checks also run while the idea queue is full; then the photos with the most reactions of all sources are staged first, before sources without a minimum. Checks read the live number (`fetch_photo_engagement(..., fresh=True)`); the 1 hour Redis cache only serves the counters of an already counted photo.
    - The post page is read through 9Router `jina-reader` using `facebook-compact-post` (`decode_compact_post_html`) with `50 s` per attempt (`_FETCH_TIMEOUT_SECONDS = 50.0`); timeouts, HTTP `422` replies, and empty/walled decodes are retried up to five attempts (`_fetch_post_html`), while parse misses on valid HTML are not retried and return `None`. The single-flight Redis claim TTL is `280 s` (`_CLAIM_TTL_SECONDS = 280`), outliving all five `50 s` attempts.
    - Grid and post reads retry up to 5 times on a timeout or a login wall (walled envelope or HTTP 422); 9Router sends `X-Proxy: auto` for the Facebook compact formats since 2026-12-23 because Facebook walls Jina's default egress; claim TTL 280 s.
  - **Quotes stay whole** (`facebook_photo_source._localize_quote`): a rewrite that lost a sentence is asked again once, then the original wording is used. Quotes over 420 characters are skipped, never cut.
    - The threshold counts every reaction (owner 2026-12-18): `_engagement_count` returns total `reactions` (the number Facebook shows under the photo), or the exact `likes` count when the total is unreadable (likes never exceed the total, so the fallback cannot admit a photo early). The DB column and API field keep the name `minimum_likes`; the UI calls it Minimum Reactions. Candidates with unknown engagement, no readable count, or a count below `minimum_likes` are skipped without downloading images, calling the builder, or recording a `_record_seen` marker; recoverable per-photo errors (including HTTP `422` and parse misses) advance `last_checked_at` while keeping `last_count`, and continue.
    - **Provider-level outages & balance cooldown** (`services/image_downloader.py:_9router_fetch`, `services/facebook_photo_engagement.py:fetch_photo_engagement`, `tasks/facebook_photo.py`):
      - `WebFetchUnavailable` (with `WebFetchBalanceUnavailable` as subclass for HTTP `402`) represents provider/router-level unavailability. For compact requests only, HTTP `400` (`unsupported format` / `no credentials`), `401`, `403`, `429`, and `5xx` raise `WebFetchUnavailable` with a safe fixed code (non-compact HTTP errors and compact HTTP `422` retain existing `HTTPStatusError` handling).
      - HTTP `402` from any provider still opens the 15-minute Redis cooldown scoped to `(base_url, provider)` so all callers (including Pinterest and Flickr) skip that provider while other providers and the Getty browser remain available; requests and errors stay in `gallery_fetch_events`.
      - When `WebFetchUnavailable` (including `402`) is raised during Mode 6 `_fetch_grid`, `_check_watched`, or `_topup_watched` / `_topup_queue`, `tasks/facebook_photo.py` stops further fetching and staging for that fanpage sweep without calling `record_check` on the failed watch (preserving `first_checked_at` and `last_checked_at`, and preventing repeated multi-source / 19-account calls even if Redis is unavailable). Prior watches committed earlier in the sweep remain, already-cached verified ready results can still be staged if reached before an outage, ready photos requiring a live refetch are deferred instead of staging missing provenance/metrics, ordinary failed/empty responses preserve source rotation, and `generate_facebook_photo_content` continues consuming already-pending `FacebookPhotoIdea` rows.
    - Eligible candidates (count >= `minimum_likes`) are sorted descending by that count (preserving discovery order for ties) and passed to `build_idea_from_candidate(..., engagement=engagement)` up to `_MIN_QUEUE_SIZE` (5), persisting `source_post_url`, `source_likes`, `source_comments`, and `source_reactions` on `FacebookPhotoIdea`.

### 6.2 Vision Classification & Filtering
- **Classifier** (`backend/app/services/facebook_content_classifier.py:110` `classify_facebook_photo`):
  - Single vision prompt categorizes photo into `"news"`, `"quote"`, `"discussion"`, or `"other"`.
  - Reject Gate: `"other"` (memes, raw photos, promos, schedules, statistics cards) rejected immediately (`facebook_content_classifier.py:16, 61`); `statistics_card: true` also rejects `"news"` and `"discussion"` (failing closed on `"discussion"` unless explicitly `false`), while leaving `"quote"` unchanged.
  - Topic Filter: If `facebook_photo_topic_filter` set, prompt enforces strict topic matching; fails closed if `on_topic` is not explicitly `True` (`facebook_content_classifier.py:74-80, 106`).
  - Incomplete Quote Gate: `facebook_photo_source.py:is_incomplete_quote` rejects empty text, trailing comma/dash/colon/semicolon or a final connector word; `_build_downloaded_idea` checks both extracted and localized quotes.
  - Repeated Quote Gate (`backend/app/services/quote_dedup.py`, owner 2026-12-21): a quote that shares 8 words in a row with (or is fully contained in) a card of the same fanpage from the last 3 days, or with a pending Facebook idea, is skipped. Failed, skipped and deleted jobs do not count. Checked when a Facebook photo becomes an idea, when an idea becomes a job, and in `ig_recreate.recreate_post_for_fanpage` (Viral Radar decision -> `skipped_dedup`).
  - Localization: Rewrites headline/quote/discussion into fanpage language (`_localize_title`, `facebook_photo_source.py:309`).
  - `facebook_photo_source.py:_build_downloaded_idea` stages pending `FacebookPhotoIdea` rows with `source_id`, `gallery_image_id` and `image_local_path`, retaining accepted originals at `facebook_photos/<fanpage_id>/<fbid>.jpg`. Rejected temporary downloads are removed; download/classify/rewrite failures remain unseen for retry. Template rendering still sources a clean subject photo.
- **Consumption, Queue Routing & UI** (`backend/app/tasks/facebook_photo.py:_consume_one`, `generate_facebook_photo_content`):
  - Task `app.tasks.facebook_photo.generate_facebook_photo_content` is routed to the **`gallery`** queue (`backend/app/tasks/celery_app.py:task_routes`, consumed by `worker-gallery`) with Beat cadence `1800` s (`options={"expires": 1700}`) and `soft_time_limit=1500` / `time_limit=1620`, handling both Brand and Group Share lane rows via `project_can_generate()`.
  - Paced 08:00–22:00 WIB with catch-up loop up to 3 ideas/tick (`_MAX_CATCHUP_PER_TICK = 3`, `facebook_photo.py`). `_consume_one` pops pending ideas FIFO (`created_at.asc(), id.asc()`), preserving existing queues while consuming newly added sorted batches highest-likes first.
  - Caption generated via `build_caption_prompt` with `with_attribution=False` (`facebook_photo.py`) to avoid crediting the competitor page.
  - **UI placement**: Brand and Group Share lane source settings (`Minimum Likes` input/save/clear in `frontend/src/components/fanpages/FacebookSourceCard.tsx`) live in `frontend/src/components/fanpages/tabs/FacebookTab.tsx`, which both `frontend/src/components/fanpages/tabs/ContentTab.tsx` and `frontend/src/components/brand/group-share/LaneContent.tsx` mount with `hideIdeas`. Brand's active `Ideas > Facebook` queue lives in `frontend/src/components/fanpages/tabs/IdeasTab.tsx`, and `frontend/src/components/fanpages/FacebookIdeaMetrics.tsx` renders read-only `Likes`, `Reactions`, `Comments`, and validated HTTP(S) `Source post` links (`source_likes`, `source_reactions`, `source_comments`, `source_post_url`) in both `IdeasTab.tsx` and `FacebookTab.tsx` (when `!hideIdeas`).

### 6.3 Per-Source Formats & Retained Originals (2026-11-04)
- **Format contract** (`backend/app/services/fb_source_format.py:format_of`, `normalize_format`, `format_for_job`): `follow`, `repost`, `template`, `chatgpt`; `follow` is stored as NULL, and missing/unknown provenance follows the template default. Job lookup uses the newest idea matching `(fanpage_id, source_gallery_image_id)`, then its source's current format.
- **Render dispatch** (`tasks/facebook_photo.py:_consume_one`): copies the idea's marker into `PublishJob.source_gallery_image_id`, generates a caption without competitor attribution and strips credit lines. `queue_override` supplies `chatgpt` for both AI design and custom-edit sources; `engine_router.py:render_queue_for` routes these to `visual` when gpt-cli applies. Render branches: [rendering-and-recreate.md §5c](rendering-and-recreate.md#5c-per-source-photo-edits--facebook-formats-2026-11-04).
- **Schema** (`backend/alembic/versions/c80000000053_facebook_source_cards.py:upgrade`): source `format`, `chatgpt_edit_prompt`, `last_fetched_at`; idea `source_id` (indexed FK, `ON DELETE SET NULL`) and `image_local_path`. `c80000000054_fb_visual_engine_to_sources.py:upgrade` converts NULL formats on legacy `fb_visual_engine='chatgpt'` fanpages into explicit `chatgpt`; runtime rendering/routing no longer reads that fanpage toggle.
- **Retention rule** (`tasks/cleanup.py:_cleanup_facebook_photos`, called by `cleanup_old_designs`): a used idea's original is deleted only after every matching job is published, none is awaiting go-live, and every go-live time is more than seven days old. No jobs, missing timestamps or any unfinished job retain it; successful deletion clears `idea.image_local_path`.

---

## 7. Mode 7: YouTube Clips

### 7.1 Pipeline Lifecycle & Video Ingestion
```
[1] Discover (yt_clip_cycle, 30m) ──► YtVideo(status="discovered")
[2] Analyze (on-demand, video queue) ──► YtClipIdea(status="pending")
[3] Consume (generate_yt_clip_content, 08-22 WIB) ──► PublishJob(status="pending_design")
[4] Render & Publish (yt_clip_render) ──► 9:16 Video + Single-line Caption
```
- **Discovery** (`backend/app/tasks/yt_clip.py:77` `discover_source`):
  - RSS feed parsed via `fetch_feed` (`backend/app/services/youtube_source.py:79`).
  - Skips YouTube Shorts (`e.is_short`, `yt_clip.py:88`).
  - Skips videos older than `yt_clip_max_video_age_days` (default 7 days) (`yt_clip.py:90`).
  - Upserts `YtVideo(status="discovered")` with `ON CONFLICT DO NOTHING` on `(fanpage_id, video_id)` (`yt_clip.py:73`).
- **On-Demand Analysis Trigger** (`yt_clip.py:384` `_dispatch_analysis`):
  - Counts pending ideas that fit the brand's current clip duration range. A queue below twice the daily count triggers analysis.
  - Gated by `blocked_until(db)`: halts if YouTube rate limit/ban detected (`yt_clip.py:387`).
  - Prioritizes new videos. Recent highlight searches that exhausted their three attempts on a transient 9Router HTTP 429 or 5xx get one additional attempt after six hours, up to seven days after failure. The worker uses the same eligibility condition when claiming the row.
  - Enqueues `analyze_video.delay(video.id)` on Celery `video` queue (`yt_clip.py:394`).

- **Block fallback proxy**: `yt_downloader._with_proxy_fallback` retries `fetch_video` / `_run_download` once through `YOUTUBE_FALLBACK_PROXY` (settings `youtube_fallback_proxy`) when YouTube blocks the VPS IP (`_is_block_error`) and no proxy was set. The URL is never logged.

### 7.2 Subtitle Extraction & Highlight Search
- **Video Skip Gates** (`yt_clip.py:182` `_skip_reason`):
  - Live streams (`is_live`, `is_upcoming`, `post_live`).
  - Shorter than 180 seconds or the brand's minimum clip length, whichever is greater. The maximum source duration is three hours.
  - Missing subtitle track (`meta.sub_track is None`).
- **Highlight Model Chain** (`backend/app/services/yt_highlights.py:333` `find_highlights`):
  - Parses JSON3 subtitles to lines and words (`yt_transcript.py:parse_json3`).
  - Formats transcript as SRT with timestamps.
  - Tries preferred models (`_PREFERRED_MODELS`: Claude Sonnet 4.6, Claude Opus 4.6, Gemini 3.8 Flash, etc.; `yt_highlights.py:38-44`) down router fallback chain within total budget of 300s (`_TOTAL_BUDGET_S = 300.0`, `yt_highlights.py:46`).
- **Pause Snapping** (`yt_highlights.py:266` `fit_clip`):
  - Snaps raw AI start/end timestamps to speech pause boundaries detected in transcript words (`nearest_pause`). Enforces clip duration within `[min_s, max_s]` (`yt_highlights.py:288`).
  - Brand clip duration settings allow up to 600 seconds. Existing pending ideas outside the chosen range remain available in the idea list and are excluded from job creation.
- **Deduplication & Overlap Prevention**:
  - `_taken_ranges` (`yt_clip.py:225`): collects all existing clip ranges for `video_id` across ALL fanpages from both `YtClipIdea` (`pending`, `used`) and active `PublishJob`.
  - `is_similar` (`yt_highlights.py:60`): drops candidate if overlap $\ge$ 30% of shorter clip (`overlap_fraction >= 0.30`, `yt_highlights.py:48`).
- **Title Validation (S2f)** (`backend/app/services/yt_clip_title.py:273` `clean_clip_title`):
  - Featured person's name MUST appear in title (`_contains_name`, `yt_clip_title.py:73`); prefixes surname if missing.
  - Drops title if no person extracted or if title exceeds max length (default 60 chars) (`yt_clip_title.py:291, 301`).
  - Strips forbidden channel names, clickbait qualifiers, and source attributions (`yt_clip_title.py:35-50`).

### 7.3 Consumption & Single-Line Captions (S12)
- **Pacing**: Consumes ideas 08:00–22:00 WIB ordered by `YtVideo.published_at.desc(), YtClipIdea.virality_score.desc()` (`yt_clip.py:449`). Bounded catch-up up to 3 clips/tick (`_MAX_CATCHUP_PER_TICK = 3`, `yt_clip.py:35, 577`).
- **Render recovery**: Mode 7 uses a 40-minute soft limit and 42-minute hard limit on `worker-video`. The stale-render sweep recovers Mode 7 jobs after 45 minutes.
- **Single-Line Caption Format** (`yt_clip.py:472-506`, `yt_clip_title.py:512` `one_line_caption`):
  - Enforces strict single line without newlines or paragraphs.
  - Hook + context sentence ≤ 180 chars (`desc_max`).
  - Strips all attribution / channel / source lines (`strip_source_lines`, `yt_clip_title.py:202`).
  - Strips gaming/sim-racing hashtags (`clean_clip_hashtags`, `yt_clip_title.py:474`). Appends exactly `hashtag_count` allowed hashtags on the same line.

### 7.4 Enhancements: voice-over, music, glitch, green screen (2026-12-08)
- **Settings contract**: `target_fanpages.yt_clip_enhance` (JSON, nullable; `null` = all enhancements off, render output identical to unenhanced clips). `parse_enhance` returns defaults on `None` or invalid payloads without raising.
- **Voice-over flow**: `segments_from_words` groups source words into ≤ 8 clip-relative segments (`MAX_TTS_CALLS = 8`). `translate_segments` skips translation when `language == "source"`; otherwise translates via ChatGPT Free (`gptcli_client.get_news_copy_endpoint`, thread `news-copy-ytdub`) with `news_copywriter._generate_with_fallback` (9Router) fallback. `build_voice_track` synthesizes each segment via `NineRouterGeminiProvider` (Gemini TTS through 9Router behind `VoiceoverProvider`), fits segments into available slots with `atempo <= 1.3` (`MAX_TEMPO = 1.3`), and places PCM in numpy at `SR = 48000`.
- **Original audio & music ducking**: `original_audio` is `"mute"` (gain `0.0`) or `"low"` (`ORIGINAL_LOW_GAIN = 0.15`). Background music (`mode`: `"off" | "random" | "track"`, `volume`: `0`–`40`%) is decoded with `-stream_loop -1` and mixed in numpy, ducked under `speech_windows` (`DUCK_GAIN = 0.35`, `DUCK_DOWN_S = 0.2`, `DUCK_UP_S = 0.4`) and peak-limited at `0.98`.
- **Translated captions**: When voice-over is enabled with `language != "source"`, `caption_words_from_segments` builds `Word` timings in the source timeline from the placed segments, which `yt_clip_render._render` writes to `captions.ass`.
- **Glitch windows**: `video_fx.glitch_windows` builds up to `GLITCH_MAX_WINDOWS = 12` windows (`"intro"` = `0..0.35` s; `"cuts"` = intro + `[-0.08, +0.20]` s around shot cuts). `_render_frames` applies `video_fx.apply_glitch` per frame when `in_windows` > 0.
- **Overlay chroma key & filter order**: Green-screen overlays (`chromakey=0x00FF00:0.18:0.08`, position `"full" | "top" | "bottom"`, timing `"start" | "end" | "loop"`) are built in `_overlay_filters` and applied in `_encoder_cmd` in strict order: **overlay → captions (`ass`) → watermark**.
- **External audio & loudnorm**: When `ClipSpec.audio_path` is set (`clip_audio.wav`), `_encoder_cmd` maps it as an extra ffmpeg input with `-af loudnorm=I=-14:TP=-1.5:LRA=11 -ac 2`, bounded with `-t`.
- **Failure policy**: `VoiceoverError` in `render_youtube_clip` calls `_fail_or_retry` (retries then fails; never publishes original-language audio instead). Missing or unreadable music/overlay assets in `_pick_music` / `_pick_overlay` return `None` and render without them.
- **Media library API & storage**: `/media-library` (bare prefix; `GET /media-library?kind=music|overlay`, `POST /media-library`, `DELETE /media-library/{id}`, `GET /media-library/enhance-options`) validates uploads via `ffprobe` (`music`: ≤ 20 MB, `10`–`600` s, audio stream; `overlay`: ≤ 40 MB, `0.5`–`60` s, video stream) and stores files under `<storage_base_path>/library/<kind>/`.
- **Migration**: `c80000000062_yt_clip_enhance_media_library.py` is additive (adds nullable `target_fanpages.yt_clip_enhance` and `media_library_items` table with `lock_timeout = '15s'` on Postgres).
- **Adding a TTS provider**: Define a class implementing `VoiceoverProvider` (`name`, `synthesize`) in `backend/app/services/voiceover_providers.py` and register an instance in `PROVIDERS`.

Code pointers:
- `backend/app/schemas/yt_clip_enhance.py:parse_enhance` - validates/normalizes `yt_clip_enhance` JSON with safe defaults.
- `backend/app/api/media_library.py:upload_media_item` - validates size/ffprobe duration/stream and stores music/overlay assets.
- `backend/app/services/voiceover_providers.py:get_provider` - resolves registered TTS provider (`NineRouterGeminiProvider` default).
- `backend/app/services/yt_clip_audio.py:build_clip_audio` - segments, translates, synthesizes, ducks music, and mixes `clip_audio.wav` in numpy.
- `backend/app/services/video_fx.py:glitch_windows` - computes clamped/merged intro and shot-cut glitch windows; `apply_glitch` mutates a copy per frame.
- `backend/app/services/video_reframe.py:_encoder_cmd` - wires overlay → captions → watermark filter chain, glitch frames, and `loudnorm` audio input.
- `backend/app/tasks/yt_clip_render.py:_render` - resolves music/overlay assets, builds clip audio, and retries/fails on `VoiceoverError`.

---

## 8. Image Gallery: Ingestion, Throttling & Labeling

### 8.1 Download Engine & Quality Gates
- **Search Backends**:
  - **Getty Images** (`backend/app/services/image_downloader.py:_9router_fetch_markdown`):
    - **Host browser service (when `gallery_getty_browser_url` is set)**: Routes Getty search/detail URLs (`_is_getty_url`) to `_getty_browser_fetch_markdown`, posting `{"url": search_url}` with `Authorization: Bearer <gallery_getty_browser_token>` via `httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False, follow_redirects=False)` to `{gallery_getty_browser_url}/search` (private Docker bridge, e.g. `http://172.17.0.1:8118`) so local traffic bypasses proxy env vars. Validates `200 {"images": [{"url": ..., "caption": ...}]}` (public `https://media.gettyimages.com/id/<digits>/...` image URLs without `..` segments, rejecting malformed payloads rather than returning empty success), sanitizes brackets/newlines in captions, and converts entries into standard `![caption](url)` markdown so gallery search, `design_images` live subject/topic lookups, and `gallery_link_import` (retaining its `w=0` check) work identically. Fails explicitly on missing token, host unavailability, or non-challenge 4xx/5xx with no fallback to Jina; logs every attempt to `gallery_fetch_events` via `_log_fetch_event` without secrets.
    - **Browser collection error & budget rules (`_collect_urls_for_phrase`, `_collect_urls_9router`, `download_images`)**: When `gallery_getty_browser_url` is set, checks a 600 s collection budget before each page/top-up, skips the `{keyword} press` top-up after any first-phrase transport/busy/auth/challenge error, preserves partial Getty URLs from earlier pages, returns partial Flickr results if Getty fails completely after Flickr saved photos, and re-raises genuine host failures (not normal empty pages) to `download_keyword.last_download_error` when neither Getty nor Flickr produced results. Blank config keeps legacy Jina behavior unchanged.
    - **Legacy 9Router / jina-reader (when `gallery_getty_browser_url` is blank)**: Fetches Getty URLs through `_9router_fetch` (`/v1/web/fetch`, `jina-reader`). Non-Getty callers (Flickr, Pinterest, Google Images, Facebook) and direct `_9router_fetch` calls always stay on 9Router regardless of `gallery_getty_browser_url`.
    - **Provenance & Transport-Scoped Block Lifecycle**: Getty downloads continue to record `source_engine="9router"` for API/dashboard compatibility. Only an explicit `403 {"error": "challenge"}` from the host browser (or `_is_bot_check_page` on legacy Jina) raises `SourceBlocked`, pauses Getty for 6 h, and records 14-day block metadata; active transport uses independent Redis keys (`GETTY_BROWSER_BLOCK_KEY` / `GETTY_BROWSER_PAUSE_KEY` for browser vs `GETTY_BLOCK_KEY` / `GETTY_PAUSE_KEY` for Jina) so a prior Jina pause never masks the first browser fetch. A valid loaded page (including an empty `{"images": []}` result) clears the active block, surfaced via `GET /gallery/source-status`. Photo search remains off in production (`gallery_scraping_paused`), with no DB `Settings` schema changes.
- **Flickr (second source, same `download_images` call)**: Flickr search (`gallery_flickr_search_url_template`, taken yesterday 00:00 .. today 23:59 WIB, `gallery_flickr_max_pages`) runs first and stores up to half of `max_num` (or full `max_num` while `getty_paused()` is true) as `source_engine="flickr"` (`_collect_urls_flickr`). When that window yields fewer than `FLICKR_MIN_NEW_URLS` (4) new URLs, it falls back across `FLICKR_FALLBACK_WINDOWS` (`(7, 2)`, `(30, 8)`, `(90, 31)` days back in WIB, 1 page each) until enough are found; F1 keywords skip these older windows while `gallery_block_f1_cars` is on (Flickr has almost only cars for them); thumbnails are upgraded to the 1024 px `_b` size (`_h` returns 410), and `captured_at` = window start. A Flickr failure is logged and Getty still runs. Off switch: `gallery_flickr_enabled`.
- **Dateline Parsing**: Regex `_CAPTION_DATE_RE` (`image_downloader.py`) extracts `captured_at` shot dates directly from Getty editorial captions (`"on August 09, 2026"`), with `getty_dates` asset-ID anchor interpolation (`anchors_from_db`, `estimate_date_from_anchors`) as fallback when a caption omits the date.
- **Quality, Original URL Retention, Pacing & Usability Gates** (`image_downloader.py:_fetch_and_store`):
  1. Time Budget: 15-minute hard execution cap (`_FETCH_LOOP_TIME_BUDGET_SECONDS = 900`).
  2. Retained Original URL & Dedup: Preserves the full signed Getty media URL (including `s=`, `w=`, `k=`, `c=` signature params) verbatim to download the image, while stripping the query string (`_dedup_key`) as `GalleryImage.source_image_url` for cross-run deduplication. Dedup runs before any pacing wait or HTTP request.
  3. Direct Getty CDN Pacing & 403/429 Stop: When `gallery_getty_browser_url` is set and the default `httpx` fetcher is used for Getty URLs, enforces at least 2 seconds between request starts in the same loop (`time.monotonic()`, sleeping only the remaining gap within the 900 s budget) and stops the current Getty batch immediately on HTTP 403 or 429 (logging status without the signed URL, without retrying or marking unrelated Flickr/Pinterest sources blocked, and retaining already-validated saved files). Non-Getty URLs and custom fetchers keep existing behavior.
  4. Per-Keyword Resolution: `gallery_downloader.download_keyword` enforces each keyword's `min_width` × `min_height` (200×200 default on `POST /gallery/keywords`, `(500, 500)` default in `download_images`) against the pre-upscale original dimensions.
  5. Upscaling: Small comps (e.g. 612px) upscaled via FSRCNN x2 + sharpen, or UltraSharpV2 + GFPGAN if `hq_upscale_enabled` (kept off on VPS).
  6. Vision Usability Gate: When `vision_gate=True` (`not pending_mode`), `gallery_labeler.gate_and_label_image` evaluates usability and labels shots before saving, failing closed on vision errors and rejecting crowd/stage/logo-only shots, screenshots, text overlays, and blurry/tiny/obstructed subjects. When `pending_mode` is active, gating and labeling are deferred to the gallery labeler. Photo authenticity and vision checks remain unchanged.

### 8.2 Event-Aware Download Throttling
- **Scheduler** (`backend/app/tasks/gallery_downloader.py:347` `download_all_keywords`):
  - Global pause kill-switch: skips if `Settings.gallery_scraping_paused == True` (`gallery_downloader.py:373`).
  - Base interval: 24 hours (`_KEYWORD_INTERVAL_HOURS = 24`, `gallery_downloader.py:43`).
- **Event Window Logic** (`gallery_downloader.py:188` `_in_event_window`):
  - Window opens before `next_event_date`: MotoGP (H-3), F1 (H-3), UFC/Boxing (H-3), other (H-2) (`_NICHE_EVENT_WINDOW_DAYS_BEFORE`, `gallery_downloader.py:102-107`).
  - Window closes: `next_event_date + 1 day` (`_EVENT_WINDOW_DAYS_AFTER = 1`, `gallery_downloader.py:185`).
   - Event date refresh (`gallery_downloader.py:refresh_keyword_event_dates`, beat 02:00 WIB) preserves `next_event_date` through event date + `_EVENT_REFRESH_HOLD_DAYS_AFTER = 2` (window's H+1 plus one timezone buffer day). After this hold, dates passed within 14 days are rechecked every 20 h (`_EVENT_PASSED_LOOKUP_INTERVAL_HOURS`, `_EVENT_PASSED_FAST_RECHECK_DAYS`); otherwise every 5 days (`_EVENT_LOOKUP_INTERVAL_DAYS`).
   - Shared policy (`backend/app/services/event_days.py:event_multiplier`, `effective_daily_target`, `news_fresh_hours`): destinations get `daily_target * 2` inside any matching niche's event window, including H+1. Detection reuses `publisher.py:_event_boosted_daily_limit` and gallery keyword dates; errors return multiplier 1. Freshness is the destination limit capped at 6 h in an event window, 12 h otherwise, based on the job's creation day in the destination timezone. News uses earliest slots, may replace untouched older news, and normal Repliz news is submitted no earlier than 45 minutes before go-live; see publishing map.
  - Inside window: news sources for fan pages in event window are checked every 15 minutes (`effective_scrape_interval_minutes = min(scrape_interval_minutes, 15)`, `tasks/news_scraper.py`).
  - Event-window live news (`services/event_days.py:is_live_event_news`): posts immediately outside normal schedule rules with minimum 10-minute gap on destination (`scheduled_for = max(now + 60s, latest + 10 min)`), bypasses daily targets, mode quotas/borrowing, grid, and sleep windows. Live event news deliveries are extra and do not consume daily target or mode quotas.
  - Inside window: interval tightens from 24h to 4h (`_EVENT_WINDOW_INTERVAL_HOURS = 4`, `gallery_downloader.py:147, 208`).
  - Tight Hourly Window: If `next_event_datetime_utc` is known, interval tightens to 1 hour (`_EVENT_TIME_TIGHT_INTERVAL_HOURS = 1`, `gallery_downloader.py:160, 206`) during estimated upload window (event time + 3h upload buffer, spanning -1h to +4h; `gallery_downloader.py:157-159`).
  - Far From Event Tiers: 3–6 days out $\to$ 48h; 7–13 days out $\to$ 96h; 14+ days out $\to$ 168h (weekly) (`_FAR_FROM_EVENT_INTERVAL_TIERS`, `gallery_downloader.py:123-140`).
  - Prominence Multiplier: `"star"` floored to ≤ 24h; `"minor"` interval multiplied by 2 (`_PROMINENCE_MINOR_MULTIPLIER = 2`, `gallery_downloader.py:173, 214-218`).
- **Stock Ceilings, Demand-Limited Browser Schedule & Eviction**:
  - Legacy (blank `gallery_getty_browser_url`): Active Tier (mentioned in scraped article within 7 days or in event window) grows toward `_ACTIVE_KEYWORD_CEILING = 500` (`allow_topup=True` outside event windows); Quiet Tier caps at `_QUIET_KEYWORD_CEILING = 60` and skips if `fresh_count >= usage_target`.
  - Demand-limited browser schedule (when `gallery_getty_browser_url` is set): `download_all_keywords` uses a bounded Redis sweep claim (`gallery:download_sweep:browser`, TTL 1500 s), skips outside event windows when `fresh_count >= usage_target` even if recently mentioned, caps needed outside event windows to `max(0, usage_target - fresh_count)` while preserving quiet (60) / active (500) ceilings, allows existing new-photo top-up inside event windows even when the fresh pool is sufficient, sorts eligible keywords event-first then oldest `last_downloaded_at` (`None` oldest) then `id`, caps each 30-min sweep to 12 requested photos per keyword and 2 dispatched keywords, and sets `allow_topup=False`. Explicit manual "Download Now" (`download_keyword.delay`) and other modes keep existing behavior.
  - Event Window Eviction: If keyword at ceiling (500) AND in event window, soft-deletes oldest 30 photos (`_EVENT_WINDOW_EVICTION_BATCH = 30`) ordered by `captured_at.asc().nullsfirst()`, `downloaded_at.asc()`, preserving `is_favorite` and `reviewed_at` rows, to make room for race weekend coverage.

### 8.3 Rich Gallery Labeling
- `settings.gallery_new_labeler` selects `app` (default) or `muse` for new gallery downloads.
- Muse downloads set `gallery_images.label_pending`; pending photos are never selectable (`gallery_filters.not_label_pending()`).
- Muse claims return pending photos only, newest first; old photos are not offered for relabeling.
- The app checks waiting photos after `gallery_muse_fallback_hours` (default 6), unless Muse holds an active lease.
- Relabeling and backfill are off (`RELABEL_AND_BACKFILL_ENABLED = False`).
- **Tasks**: `label_gallery_image` (`backend/app/tasks/gallery_labels.py:32`) and safety net `label_new_gallery_images` (`gallery_labels.py:90`).
- **Budget Control**: Redis counter `reserve(s.gallery_labeling_daily_cap)` (`backend/app/services/gallery_label_budget.py:34`). Drops task if daily cap reached (`gallery_labels.py:50, 120`). Safety net caps at `min(daily_cap, 40)` per tick (`gallery_labels.py:100`).
- **Vision Schema** (`backend/app/services/gallery_labeler.py:69` `LABEL_PROMPT`):
  - Analyzes image at max 512px thumbnail (`gallery_labeler.py:112`).
  - Extracts sport, venue, shot_type (13 categories), people_count, activity (22 categories), expression (11 categories), context (session, rain, night, circuit_visible), livery/kit colors, event series/name/year/session, and short caption (`gallery_labeler.py:13-44, 69-99`).
  - Merges into `GalleryImage.attributes` JSON (`gallery_labels.py:67, 126`).

---

## 9. Comprehensive Content Skip Gates Summary

Cleanup keeps media while an active `viral_only` link still waits for Radar within `radar_track_max_age_h` (default 48 hours).

| Mode | Skip Gate Condition | Action Taken | Exact Location |
|---|---|---|---|
| **1 (IG)** | Crawl sleep window (01:00–06:00 WIB) | Entire crawl wave skipped | `backend/app/tasks/crawler.py:48-61` |
| **1 (IG)** | IG Post older than `max_post_age_days` | Post discarded | `backend/app/tasks/crawler.py:299-301` |
| **1 (IG)** | Video, Reel, or video-only album | Post discarded | `backend/app/tasks/crawler.py:310, 316` |
| **1 (IG)** | URL not matching Instagram CDN host regex | Download blocked (SSRF guard) | `backend/app/tasks/image_saver.py:39-44` |
| **1 (IG)** | Fanpage source trigger is `viral_only` | Skipped during crawl fanout (waits for Radar) | `backend/app/tasks/fan_out.py:125-130` |
| **2 (News)** | robots.txt disallows fetch | Scrape aborted with PermissionError | `backend/app/services/news_scraper.py:230, 256` |
| **2 (News)** | Article page contains HLS streaming markers (.m3u8) | Skipped as video content | `backend/app/services/news_scraper.py:472-473` |
| **2 (News)** | Article published older than `source.max_age_days` | Skipped as stale news | `backend/app/tasks/news_scraper.py:253-259` |
| **2 (News)** | Title/content extraction failed (non-transient) | Saved as `status=skipped` stub to prevent retry | `backend/app/tasks/news_scraper.py:189-215` |
| **2 (News)** | Editorial Gate judges `post_worthy == False` | Discarded for that fanpage | `backend/app/tasks/news_copywriter.py:105-106` |
| **4 (Disc)** | Current WIB hour outside 08:00–22:00 | Sweep exits immediately | `backend/app/tasks/discussion.py:617-618` |
| **4 (Disc)** | Count today $\ge$ `_target_by_now(quota)` | Idea consumption deferred to later slot | `backend/app/tasks/discussion.py:654-655` |
| **4 (Disc)** | General topic fails dual fact-check twice | Candidate discarded, cycle skipped | `backend/app/tasks/discussion.py:416-420` |
| **4 (Disc)** | Idea's source article already has publish job | Idea status marked `skipped` | `backend/app/tasks/discussion.py:548-554` |
| **5 (Pin)** | Image resolution $< 400\times 400$ | Candidate dropped, unlinked | `backend/app/services/pinterest_source.py:184-190` |
| **5 (Pin)** | Watermark detected or vision quality check fails | Candidate dropped, unlinked | `backend/app/services/pinterest_source.py:202-206` |
| **5 (Pin)** | Vision cannot identify subject or verify description | Candidate dropped, unlinked | `backend/app/services/pinterest_source.py:218-220` |
| **6 (FB)** | Source `minimum_likes` set and total reactions (or Likes when the total is unreadable) missing or below threshold | Photo not downloaded or marked seen; re-checked until 30 h after its first check | `backend/app/tasks/facebook_photo.py:_topup_queue` |
| **6 (FB)** | Vision classifies photo as `"other"` | Candidate discarded | `backend/app/services/facebook_content_classifier.py:16, 90-91` |
| **6 (FB)** | `topic_filter` active and `on_topic` is not `True` | Candidate discarded (fail-closed) | `backend/app/services/facebook_content_classifier.py:106, 135` |
| **6 (FB)** | Downloaded image dimensions differ from viewer metadata | Temporary file removed. Photo stays unseen for retry. | `backend/app/services/facebook_photo_source.py:build_idea_from_candidate` |
| **6 (FB)** | Quote ends with separator punctuation or connector word / is empty | Candidate discarded | `backend/app/services/facebook_photo_source.py:is_incomplete_quote` |
| **7 (YT)** | Video is Short, or channel video $> \text{max\_age}$ | Video skipped during discovery | `backend/app/tasks/yt_clip.py:88-91` |
| **7 (YT)** | Pending idea queue $\ge 2 \times \text{daily\_count}$ | Video analysis deferred | `backend/app/tasks/yt_clip.py:389-390` |
| **7 (YT)** | Video duration $< 180$s or $> 3$ hours, or no subtitles | Video status marked `skipped` | `backend/app/tasks/yt_clip.py:182-195` |
| **7 (YT)** | Highlight overlap $\ge 30\%$ with existing clip range | Highlight dropped | `backend/app/tasks/yt_clip.py:284-289` |
| **7 (YT)** | Highlight title missing featured person's name (S2f) | Highlight dropped at idea creation | `backend/app/tasks/yt_clip.py:298-303` |
| **Gallery** | Global pause setting enabled (`gallery_scraping_paused`) | Entire download sweep skipped | `backend/app/tasks/gallery_downloader.py:373-375` |
| **Gallery** | Keyword at ceiling and outside event window | Download skipped | `backend/app/tasks/gallery_downloader.py:394-400, 416-418` |
| **Gallery** | Quiet keyword fresh count $\ge$ usage target | Download skipped | `backend/app/tasks/gallery_downloader.py:419-424` |
| **Gallery** | Download time budget exceeds 15 minutes | Search loop breaks, defers remaining URLs | `backend/app/services/image_downloader.py:390-396` |
| **Gallery** | `classify_and_gate_image` labels image unusable | File unlinked and rejected | `backend/app/services/image_downloader.py:469-472` |
| **Gallery** | Daily labeling cap reached in Redis | Label task skipped / tick halted | `backend/app/tasks/gallery_labels.py:51, 121, 141` |

---

## 10. Research Desk Idea Supply

- **Brief and intake** (`backend/app/services/research_desk.py:build_brief`, `pack_schema`, `submit_pack`): Muse research supports `f1`, `motogp`, `health`; `ai_video_researcher != "muse"` returns idle. One pack serves exactly one channel (`MAX_CHANNELS_PER_PACK = 1`), at most 10 packs/request. Brief channels sort by idea-bank coverage then channel ID; `bank_target` is daily count × `ai_video_idea_bank_days`. Live fills the bank; pilot also caps waiting Muse reviews at `muse_pilot_packs`. `go_live` releases held Muse pilot ideas according to score.
- **Template contract** (`research_desk.py:template_item`, `_check_variant`): exports per-length `clip_prompts_by_clips`, narration plans and engine-specific word budgets via `prompt_engine_for`. Non-vehicle templates reject `vehicle_preset`/`team_livery`. Health has its own guide. `real_names_allowed` permits real maker/model/team/sponsor names while still rejecting detected person names; ordinary templates reject detected real names. Variables are rendered and validated before acceptance.
- **Subject uniqueness** (`research_desk.py:used_subjects`, `_check_variant`): newest 500 non-rejected ideas from the last `TOPIC_DAYS = 30` supply cross-channel exclusions; checks also include variants accepted in this submission. Same-channel normalized-topic checks remain. `backend/app/services/topic_similarity.py:subject_of`, `subject_tokens`, `similar_subjects` compare text before the first colon, strip stop words/year/sport tokens, singularize long trailing-s tokens and allow prefixes of at least 4 characters. At least 60% of the smaller token set must match. This is lexical subject matching, separate from the AI news-story dedup.

---

## Verified claims

1. `backend/app/services/nine_router.py:_DEFAULT_DISCUSSION_MODEL` defaults to `FlashFast`. `ai_caption.py:ROUTER_MODEL_FALLBACKS` contains FlashFast, three Gemini 3.8 Flash IDs, and Luna. Direct Gemini/Groq remains the last failover after 9Router.
2. `backend/app/services/model_health.py:128` - Model health probing strictly asserts that model names starting with "cx/" are never probed.
3. `backend/app/services/ai_caption.py:253` - OpenAI SDK max_retries is set to 0 to prevent internal retries from stacking on top of ROUTER_MODEL_FALLBACKS.
4. `backend/app/services/news_copywriter.py:623` - If Groq output fails JSON parsing, it retries once via Gemini before failing.
5. `backend/app/tasks/crawler.py:36` - IG crawl wave enforces a 90-minute hard deadline after which busy viewer accounts are skipped.
6. `backend/app/services/news_scraper.py:245` - RSS feed fetching deliberately bypasses Scrapling to avoid synthetic HTML wrappers breaking XML title tags.
7. `backend/app/tasks/news_copywriter.py:31` - Breaking news fanout stagger is shortened to 5-90s compared to the normal 60-1500s stagger.
8. `backend/app/tasks/discussion.py:402` - Mode 4 general-knowledge hot-take claims undergo an independent cross-check on Groq after passing primary router fact-checking.
9. `backend/app/tasks/pinterest.py:67` - Mode 5 idea consumption has a catch-up loop capped at 3 ideas per tick to recover from bursty survival rates.
10. `backend/app/services/facebook_photo_source.py:_parse_grid_candidates` reads Facebook's signed viewer URL from the decoded `facebook-compact-grid` JSON payload (`facebook_photo_compact.decode_compact_grid_html`, no full HTML fallback). The former thumbnail-size upgrade preserved the grid crop.
11. `backend/app/tasks/yt_clip.py:389` - YouTube video analysis is dispatched only on demand when pending ideas fall below 2x daily count.
12. `backend/app/tasks/gallery_downloader.py:406` - When a gallery keyword at its 500 ceiling enters its event window, it soft-deletes its 30 oldest photos to make room for race weekend photos.
