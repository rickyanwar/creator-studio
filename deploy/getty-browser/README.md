# getty-browser

Private host HTTP service for loading Getty search and photo listing previews via
host Chrome (`/usr/bin/google-chrome`), Patchright `1.64.4`, `xvfb-run`, and the
STB SOCKS5 proxy (`socks5://100.77.191.71:1080`).

## Contract & Behavior

- **Private bind**: Defaults to `127.0.0.1:8118` in code; set
  `GETTY_BROWSER_BIND=172.17.0.1` in `/etc/getty-browser.env` so Studio's
  `worker-gallery` container can reach `http://172.17.0.1:8118`. Never expose on
  `0.0.0.0` or a public IP.
- **Required secrets/proxy**: `GETTY_BROWSER_TOKEN` and `GETTY_BROWSER_PROXY`
  must both be non-empty at startup (no direct fallback when proxy is missing).
- **Single-browser capacity**: Runs at most one Chrome instance at a time behind a
  bounded lock (`GETTY_BROWSER_LOCK_WAIT_S=55`), ensuring no new browser overlaps
  an earlier one during ordinary execution or cleanup.
- **Timeouts**: Studio clients should use a **180 s** request timeout to cover
  up to `55 s` lock wait + `100 s` browser deadline (`60 s` navigation
  `domcontentloaded` + `30 s` render wait + startup/extraction) + bounded
  cleanup margin (`2.5 s` page close + `2.5 s` browser close).
- **URL allowlist**: `POST /search` accepts only HTTPS `www.gettyimages.com` or
  `gettyimages.com` URLs with path `/search/2/image` or `/photos/<slug>` (no
  userinfo, port, fragment, or path traversal). Invalid auth/URL requests are
  rejected before acquiring the browser lock or launching Chrome.
- **No challenge bypass**: Uses normal navigation (`headless=False`,
  `wait_until="domcontentloaded"`, `wait_for_timeout(30000)`). Initial HTTP 403
  responses can resolve into a normal Getty results page after 30 s; if the
  final page remains a verification/block page or has zero images after an
  initial 403, it fails closed with `403`.
- **Automatic search schedule**: Automatic Getty search stays paused until
  deployed and verified; once verified, enable the demand-limited schedule
  (owner authorized enabling after deploy and verification).
- **No secret logging**: Bearer tokens and signed `media.gettyimages.com` URLs
  are never logged.

### Endpoints

- `GET /health` → `200 {"ok": true, "busy": false}` (lightweight liveness check).
- `POST /search` (`Authorization: Bearer <token>`, `{"url": "https://www.gettyimages.com/search/2/image?..."}`):
  - `200 {"images": [{"url": "https://media.gettyimages.com/id/...jpg?...", "caption": "..."}]}`
    (includes `200 {"images": []}` only for an ordinary `2xx/3xx` Getty page with
    an explicit empty-result marker and no challenge/error markers)
  - `400 {"error": "bad_request" | "invalid_url"}`
  - `401 {"error": "unauthorized"}`
  - `403 {"error": "challenge"}` (final page remained blocked/verification, or initial 403 with zero images)
  - `413 {"error": "body_too_large"}`
  - `502 {"error": "..."}` (navigation error, proxy failure, upstream `>=500` or non-403 `>=400`, foreign destination, blank/unproven/malformed page)
  - `503 {"error": "busy"}` (single browser stayed busy past `GETTY_BROWSER_LOCK_WAIT_S`)

## Operator Install (VPS Host & App Integration)

Run as `root` on the VPS host:

1. **Install and start the host service**:

```bash
install -d -m 755 /opt/getty-browser
cp /opt/studio/deploy/getty-browser/server.py /opt/getty-browser/server.py

cp /opt/studio/deploy/getty-browser/getty-browser.env.example /etc/getty-browser.env
chmod 600 /etc/getty-browser.env
# Generate a token and edit /etc/getty-browser.env:
openssl rand -hex 32
# Required host env in /etc/getty-browser.env:
#   GETTY_BROWSER_TOKEN=<generated-token>
#   GETTY_BROWSER_BIND=172.17.0.1
#   GETTY_BROWSER_PROXY=socks5://100.77.191.71:1080
#   GETTY_BROWSER_CHROME_PATH=/usr/bin/google-chrome

cp /opt/studio/deploy/getty-browser/getty-browser.service /etc/systemd/system/getty-browser.service
systemctl daemon-reload
systemctl enable --now getty-browser
```

Inspect service health and logs:

```bash
systemctl status getty-browser --no-pager
journalctl -u getty-browser -n 50 --no-pager
```

2. **Configure Studio `/opt/studio/.env` and apply to all services**:

Add the matching host URL and token to `/opt/studio/.env`:

```dotenv
GALLERY_GETTY_BROWSER_URL=http://172.17.0.1:8118
GALLERY_GETTY_BROWSER_TOKEN=<same-token-as-GETTY_BROWSER_TOKEN>
```

Apply the `.env` update across all services without rebuilding, without
`--force-recreate`, and without a selective worker-only restart:

```bash
cd /opt/studio && docker compose -f docker-compose.server.yml up -d --no-build
```

3. **Enable demand-limited schedule after verification**:

Keep automatic Getty search paused until the verification checks below succeed.
Once deployed and verified (with owner authorization), enable the demand-limited
schedule.

## Verification

1. **Host liveness check**:
   ```bash
   curl -sf http://172.17.0.1:8118/health
   ```
2. **From the `worker-gallery` Docker container**:
   ```bash
   docker compose -f /opt/studio/docker-compose.server.yml exec -T worker-gallery \
     python -c '
   import urllib.request
   with urllib.request.urlopen("http://172.17.0.1:8118/health", timeout=5) as r:
       print(r.status, r.read().decode())
   '
   ```
3. **Authenticated search smoke test from container** (token handling):
   - Read `GALLERY_GETTY_BROWSER_TOKEN` from `os.environ` inside the container
     (after running `docker compose -f docker-compose.server.yml up -d --no-build`);
     never pass the token on the command line (e.g., `curl -H "Authorization: ..."`),
     never `echo` or `print` the token value, and never store real tokens in repo files.
   - If running a pre-`.env` smoke test on the host before configuring `/opt/studio/.env`,
     read `GETTY_BROWSER_TOKEN` directly from `/etc/getty-browser.env` inside Python
     without printing it.
   ```bash
   docker compose -f /opt/studio/docker-compose.server.yml exec -T worker-gallery \
     python -c '
   import json, os, urllib.request
   req = urllib.request.Request(
       "http://172.17.0.1:8118/search",
       data=json.dumps({"url": "https://www.gettyimages.com/search/2/image?family=editorial&phrase=marc+marquez&sort=newest&page=1"}).encode(),
       headers={
           "Authorization": "Bearer " + os.environ["GALLERY_GETTY_BROWSER_TOKEN"],
           "Content-Type": "application/json",
       },
       method="POST",
   )
   with urllib.request.urlopen(req, timeout=180) as r:
       data = json.loads(r.read().decode())
       print("status:", r.status, "images:", len(data.get("images", [])))
   '
   ```

## Failure Modes & Rollback

### Common failures
- **Service exits immediately (`status=1`)**: `GETTY_BROWSER_TOKEN` or `GETTY_BROWSER_PROXY` is empty/missing in `/etc/getty-browser.env`.
- **`502` (`navigation_error` / `browser_failed` / `upstream_http_error`)**: STB SOCKS5 proxy (`100.77.191.71:1080`) or Tailscale unreachable, Chrome executable missing, Xvfb failed, or Getty returned an upstream error/unexpected page. Check `tailscale status`, `/usr/bin/google-chrome --version`, and `journalctl -u getty-browser -n 100`.
- **`403 {"error": "challenge"}`**: Getty returned an unresolved security verification page after 30 s. Keep automatic gallery photo search paused (or clear `GALLERY_GETTY_BROWSER_URL` and `GALLERY_GETTY_BROWSER_TOKEN`) and inspect STB proxy health; do not add challenge bypass logic.
- **`503 {"error": "busy"}`**: Another search held the single browser lock longer than `55 s`. Ensure client timeout is `>= 180 s` and avoid concurrent gallery search bursts.

### Rollback
1. Disable Getty host routing in Studio's `/opt/studio/.env` by clearing
   `GALLERY_GETTY_BROWSER_URL` and `GALLERY_GETTY_BROWSER_TOKEN`, then update all
   services cleanly with plain `up -d --no-build` (no `--force-recreate`, no
   selective worker-only restart):
   ```bash
   cd /opt/studio && docker compose -f docker-compose.server.yml up -d --no-build
   ```
2. Stop and disable the host service:
   ```bash
   systemctl disable --now getty-browser
   ```
3. Optionally remove `/etc/systemd/system/getty-browser.service`, `/etc/getty-browser.env`, and `/opt/getty-browser/`, then run `systemctl daemon-reload`.
