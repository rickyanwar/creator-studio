# 9Router 0.6.3 Compact Jina Patch

Version: `1.2.0` (`9router@0.6.3`)

This bundle adds three compact Jina Reader formats to 9Router's `/api/v1/web/fetch` route (`route.js`) so Studio can fetch public Facebook post/grid pages and Pinterest image grids within a 30,000-token budget instead of returning full HTML or unfiltered markdown:

- `facebook-compact-post` — public Facebook post URL `/<owner>/posts/<numeric-photo-ID>`
- `facebook-compact-grid` — public Facebook grid URL `/<owner>/photos`, `/profile.php?id=<digits>&sk=photos`, or `/people/<name>/<digits>/?sk=photos` (with optional `_cb` query param)
- `pinterest-image-grid` — public Pinterest board `/<user>/<board>/` or pin search `/search/pins/?q=<query>`

## Hashes (`9router@0.6.3` `app/api/v1/web/fetch/route.js`)

- **Original SHA256**: `919f7d9595f1fd89991c9df29f0e75cde33e3a6f2466802ad88b1ceb0cc22e00`
- **Patched SHA256 (`1.2.0`, default adjacent helper mode)**: `47708892078518d954a28144994456e05f23fcfad6360f6ee66e6cba424cf51d`
- **Previous Patched SHA256 (`1.1.0`, auto-upgraded by `1.2.0`)**: `b124d26e2d5d4138a0ede2f426df5b53de6a4013a19ca20e607b8b3308f5237e`

## Files

- `patch_router.py` — deterministic, anchored patcher for `route.js` (refuses unknown hashes and missing/repeated anchors; idempotent on already-patched files; never modifies `.notes/router-fixture/route.js`).
- `compact_jina.cjs` — pure helper for strict HTTPS Facebook URL validation, static Jina compact request building (`Accept: application/json`, `X-Respond-With: html`, `X-Target-Selector: #studio-compact-reader-result`, `X-Token-Budget: 30000`, `X-Timeout: 35`, 45s transport timeout), and strict response/budget validation (`usage.tokens` finite non-negative integer `<= 30000`, single `<pre id="studio-compact-reader-result">` marker, key redaction).
- `compact_reader.js` — static injected script (adapted from `.notes/router-fixture/compact_reader.prototype.js`) that extracts only preloaded public JSON (`script[type="application/json"][data-sjs]`) with bounded traversal and a 25s polling deadline.
- `compact_jina.test.js` — Node tests (`node --test`) covering `compact_reader.js`, `compact_jina.cjs`, and VM execution of both unpatched and patched real `route.js` fixtures.
- `test_patch_router.py` — Python unit tests (`python3 -m unittest`) covering hash/anchor guards, dry-run, idempotency, backups, and rollback.

## How the Patch Works

1. **Module `16514` `j()` (format, URL gate & credential proxy forwarding)**:
   - When `provider === "jina-reader"` and `format` is `"facebook-compact-post"`, `"facebook-compact-grid"`, or `"pinterest-image-grid"`, `j()` bypasses ONLY Jina's `providerConfig.formats` whitelist, validates the target URL immediately via `validateCompactTarget(url, format)`, and passes `credentials?.providerSpecificData` into `m()`. Invalid URLs fail with HTTP `400` before `m()` or any Jina request runs.
   - All other formats (`markdown`, `html`, `text`, unknown formats) and all other providers (`firecrawl`, `tavily`, `exa`, `ollama`, `tinyfish`) run the exact original whitelist check and handler unchanged.
2. **Module `16514` `m()` (Jina handler + relay transport)**:
   - In compact mode, `m()` calls `buildCompactJinaRequest({ url, format, apiKey })`, validates the selected account's `providerSpecificData` via `resolveCompactProxyConfig` (failing closed with `502` if a `proxyPoolId` / `strictProxy` is configured without a resolved `vercelRelayUrl` or proxy URL), and dispatches through chunk `9609` module `39609`'s existing `proxyAwareFetch(url, options, proxyConfig)` with the 45s `AbortController` timeout and Latin-1 header sanitization. 9Router's `proxyAwareFetch` adds `x-relay-target` / `x-relay-path` when `vercelRelayUrl` is set.
   - Preserves upstream HTTP `402` / non-2xx status and in-body Jina JSON error envelope codes (`402`, `429`, `5xx`, etc.) with safe redacted messages (for `402`, ensuring both `InsufficientBalanceError` and `Account balance not enough` appear within the first 200 characters whenever both are present in the upstream response, without inventing balance errors).
   - Rejects malformed JSON, missing/invalid/duplicate markers, missing/invalid `usage.tokens`, over-budget `tokens > 30000`, or invalid compact payloads with request-scoped HTTP `422` (`"Compact Facebook response unusable"` or `"Compact Pinterest response unusable"`, no fallback-rule trigger words, no account cycling across keys). On valid `0..30000` usage with an explicit Facebook compact error marker (`{"error":"..."}`), preserves the small marker and real `usage.tokens` as HTTP `200` so Studio's decoder fails closed without cycling keys. Never auto-retries with full HTML.
   - Ordinary formats (`markdown`, `html`, etc.) continue calling `f(...)` (`globalThis.fetch`) with zero header/body/response changes.
3. **Module `86139` `r()` (routing & account rotation)**:
   - Completely untouched. Account selection, token refresh, lock handling, and HTTP `402` account fallback rotation across all available Jina accounts behave identically to unpatched `9router@0.6.3`.

## Rollout Order

Deploy and verify the 9Router patch **before** enabling compact formats in Studio (and **before** activating new Jina keys). On an unpatched `9router@0.6.3` instance where `AI_PROVIDERS["jina-reader"].fetchConfig.formats` is `["markdown", "html", "text"]`, `j()` rejects `facebook-compact-post`, `facebook-compact-grid`, and `pinterest-image-grid` with HTTP `400` before calling `m()`, preventing accidental full-HTML requests.

## Pinterest image grid

- **Format name**: `pinterest-image-grid` (added to `COMPACT_FORMATS` in `compact_jina.cjs` and dispatched by `patch_router.py` `1.2.0`).
- **Measured numbers (live, 2026-12-21)**: plain markdown on a Pinterest board or pin search uses `1,571–1,843` tokens (~16 s); sending `X-Respond-With: markdown` with `X-Target-Selector: img[src*='pinimg.com']` (and no `injectPageScript`, which would add a flat 4,000 tokens) returns the exact same images in `972–1,188` tokens (~4 s). Empty pages return HTTP `422` (`AssertionFailureError: No content available ... with target selector img[src*='pinimg.com']`).
- **Rotation and relays**: `402` account fallback rotation and per-account `proxyAwareFetch` relays/proxies work identically to the Facebook compact formats.
- **Deployment and rollout**: `route.js` requires `patch_router.py` `1.2.0` (which adds `"pinterest-image-grid"` to `j()` and `m()`). Running the same apply command (`--in-place --backup "$BACKUP_DIR/route.js.orig" --copy-helpers --json`) automatically upgrades an existing `1.1.0` `route.js` (`b124d26e...`) to `1.2.0` (`"upgraded_from": "1.1.0"`), stores the rebuilt original `0.6.3` `route.js` in `--backup` so `--rollback` continues to work, and copies the updated `compact_jina.cjs` helper. Restart 9Router, and roll out **9Router first, then Studio** (an unpatched or `1.1.0` router returns HTTP `400`, allowing Studio to fall back to plain markdown).

## Operations Examples

Assume `ROUTE_JS` points to the installed `9router` `app/api/v1/web/fetch/route.js` and `BACKUP_DIR` is a root-owned backup directory outside the Next.js app directory.

### 1. Preflight (Read-Only Check & Dry-Run)

```bash
python3 deploy/9router-jina-compact/patch_router.py \
  --target "$ROUTE_JS" \
  --check \
  --json
```

Verify `"status": "patched"` (ready to apply) or `"already_patched"`, and `"original_sha256": "919f7d9595f1fd89991c9df29f0e75cde33e3a6f2466802ad88b1ceb0cc22e00"`.

### 2. Apply (Adjacent Helpers — Recommended)

```bash
python3 deploy/9router-jina-compact/patch_router.py \
  --target "$ROUTE_JS" \
  --in-place \
  --backup "$BACKUP_DIR/route.js.orig" \
  --copy-helpers \
  --json
```

Optional alternative using an explicit absolute installed helper directory (requires copying `compact_jina.cjs` and `compact_reader.js` to `/opt/9router-local-fixes/jina-compact/`):

```bash
python3 /opt/9router-local-fixes/jina-compact/patch_router.py \
  --target "$ROUTE_JS" \
  --in-place \
  --backup "$BACKUP_DIR/route.js.orig" \
  --helper-path /opt/9router-local-fixes/jina-compact/compact_jina.cjs \
  --json
```

### 3. Post-Apply Syntax & Hash Verification

```bash
sha256sum "$ROUTE_JS"
node --check "$ROUTE_JS"
node --check "$(dirname "$ROUTE_JS")/compact_jina.cjs"
node --check "$(dirname "$ROUTE_JS")/compact_reader.js"
```

### 4. Rollback

```bash
python3 deploy/9router-jina-compact/patch_router.py \
  --target "$ROUTE_JS" \
  --rollback \
  --backup "$BACKUP_DIR/route.js.orig" \
  --json
sha256sum "$ROUTE_JS"
node --check "$ROUTE_JS"
```

## Running Local Tests & Fixtures

`.notes/router-fixture/route.js` and `.notes/router-fixture/9router-autoupdate.py` are local, git-ignored production fixtures. Never commit or track raw third-party 9Router package files in Git.

- **With local fixtures present**: copy the exact files from the host/package before running the full suite:
  - `<9router-pkg>/app/.next-cli-build/server/app/api/v1/web/fetch/route.js` -> `.notes/router-fixture/route.js`
  - `/root/.hermes/scripts/9router-autoupdate.py` -> `.notes/router-fixture/9router-autoupdate.py`
- **Clean clone without local fixtures**: fixture-dependent tests in `compact_jina.test.js`, `test_patch_router.py`, and `test_patch_autoupdater.py` explicitly skip (`SKIP`), while all synthetic helper, key-replacement, and watchdog tests still run.

```bash
node --check deploy/9router-jina-compact/compact_jina.cjs
node --check deploy/9router-jina-compact/compact_reader.js
node --test deploy/9router-jina-compact/compact_jina.test.js
python3 -m unittest discover -s deploy/9router-jina-compact -p 'test_*.py' -v
```

## Key Staging & Pool Watchdog (VPS)

Standardized runtime locations:

- Runtime compact bundle directory: `/opt/9router-local-fixes/jina-compact/` (`patch_router.py`, `compact_jina.cjs`, `compact_reader.js`, `patch_autoupdater.py`, `replace_jina_keys.py`)
- Watchdog script path: `/root/.hermes/scripts/jina_pool_watchdog.py`

- `replace_jina_keys.py` prefers active `cloudflare` proxy pools (`isActive = 1`, `testStatus` in `active`/`unknown`/`NULL`, usable HTTPS `proxyUrl`) and spreads keys round-robin across them; it falls back to `vercel` pools (`isActive = 1`, `testStatus = 'active'`, usable HTTPS `proxyUrl`) only when no usable Cloudflare pool exists. Staged `providerConnections.name` is set to the full API key (treat `name` as a secret; never print, log, or include it in alerts).
- `probe_jina_keys.py` probes active non-`active`/non-402 `jina-reader` keys through their assigned HTTPS relays (`isActive = 1`, `testStatus` in `active`/`unknown`/`NULL`) against `https://www.iana.org/help/example-domains` with `User-Agent: node` and verifies `"Example Domains"` within the 5000-token budget.
- `jina_pool_watchdog.py` outputs aggregate counts only (never connection names, keys, or raw IDs).

Register the Hermes pool watchdog cron (every 5 minutes, using the same dual alert targets configured for `agy-gateway-account-alert`, without phone IDs or secrets in docs):

```bash
install -d -m 0750 /opt/9router-local-fixes/jina-compact /root/.hermes/scripts /root/.hermes/cron
install -m 0755 deploy/9router-jina-compact/jina_pool_watchdog.py /root/.hermes/scripts/jina_pool_watchdog.py
python3 /root/.hermes/scripts/jina_pool_watchdog.py --dry-run

hermes cron add 'every 5m' --name jina-pool-watchdog --script jina_pool_watchdog.py --no-agent --deliver '<same dual targets as existing agy-gateway-account-alert>' --no-wrap-response
```

## Preserving Compact Jina Across 9Router Auto-Updates

**Owner-approved policy:** Keep the currently working 9Router version (`0.6.3`) live until a patch for any newer version passes verification. Do not disable `9router-autoupdate.timer` or alter unrelated updater invariants (STB relay transport patch, PM2 rollback, DB/settings protection).

`patch_autoupdater.py` (`PATCH_VERSION = "1.0.0"`) patches `/root/.hermes/scripts/9router-autoupdate.py` (expected original SHA256 `079b2c86a5a048b271824b0a18722b82278990e833e6ec6c142ffd1a81f62c9b`, patched SHA256 `893c9fc09a7cd07603e2dea47020f83b3b61bc5a85a9a2e6038e6e048fa526b7`) inside `patches(package)` right after the existing STB relay patch and regression check:

1. Derives the staged candidate route `package / 'app/.next-cli-build/server/app/api/v1/web/fetch/route.js'`.
2. Runs `/usr/bin/python3 /opt/9router-local-fixes/jina-compact/patch_router.py --target <route> --in-place --backup <TemporaryDirectory>/route.js.orig --copy-helpers --json` via the updater's `run()` helper (temporary backup lives outside the staged candidate).
3. Verifies `node --check` on the staged `route.js`, `compact_reader.js`, and `compact_jina.cjs`.
4. If the newer 9Router `route.js` hash is unsupported or `/opt/9router-local-fixes/jina-compact` is missing, `run()` raises `RuntimeError` inside `patches(package)` and aborts the staged update **before** any live directory swap, PM2 restart, or backup/transaction write.

### Bundle Installation & Updater Patching (VPS)

Install the compact bundle in the root-owned directory `/opt/9router-local-fixes/jina-compact` (`patch_router.py`, `compact_jina.cjs`, `compact_reader.js`), then preflight and apply `patch_autoupdater.py`:

```bash
# 1. Preflight (read-only)
python3 /opt/9router-local-fixes/jina-compact/patch_autoupdater.py \
  --target /root/.hermes/scripts/9router-autoupdate.py \
  --check \
  --json

# 2. Apply in place with exclusive 0600 backup (user-supplied path)
python3 /opt/9router-local-fixes/jina-compact/patch_autoupdater.py \
  --target /root/.hermes/scripts/9router-autoupdate.py \
  --in-place \
  --backup /root/.local/share/9router-autoupdate/9router-autoupdate.py.orig \
  --json

# 3. Verify syntax and preflight (no live swap)
python3 -m py_compile /root/.hermes/scripts/9router-autoupdate.py
python3 /root/.hermes/scripts/9router-autoupdate.py --check
```

### Updater Rollback

```bash
python3 /opt/9router-local-fixes/jina-compact/patch_autoupdater.py \
  --target /root/.hermes/scripts/9router-autoupdate.py \
  --rollback \
  --backup /root/.local/share/9router-autoupdate/9router-autoupdate.py.orig \
  --json
sha256sum /root/.hermes/scripts/9router-autoupdate.py
```
