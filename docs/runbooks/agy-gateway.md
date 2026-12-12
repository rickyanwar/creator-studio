# agy-gateway — operator runbook

Owner plan: `PLAN.md` (decisions are final there). This page is how to run it.

## 1. What it is

`agy-gateway` is a host systemd service on the VPS (`deploy/agy-gateway/`, Python 3.12 stdlib only, env file `/etc/agy-gateway.env`, listening on `172.17.0.1:8097`) that sits in front of 9Router (`http://127.0.0.1:20128`) as an OpenAI-compatible proxy. It routes eligible text and vision `POST /v1/chat/completions` calls to the Antigravity CLI (`agy -p`) first using the low model (`AGY_MODEL=gemini-4-hydrogen-low`), and falls back to 9Router whenever `agy` is ineligible, busy, cooling down, or fails.

## 2. Routing rules

- **Eligible requests (`POST /v1/chat/completions`)**: non-streaming (`stream` false/omitted), no `tools`/`functions`/`tool_choice`, `n <= 1`, text + data-URI images only (up to `AGY_MAX_IMAGES=6`; broken images are forwarded), body up to `AGY_MAX_BODY_BYTES=25000000` (larger bodies are forwarded), model not in `AGY_FORWARD_MODELS` (and not containing `"image"`), model not in `AGY_UPSTREAM_FIRST_MODELS` (see below), bearer key in `AGY_GW_ALLOWED_KEYS`, `SessionScheduler` assigns an active `agy` block account, and `Policy.try_acquire()` succeeds → runs `agy -p` in a fresh temp directory under `AGY_WORK_DIR=/var/lib/agy-gateway/work`, returns OpenAI-shaped JSON with `model: "agy/<model>"` and header `X-Engine: agy`.
- **Bypass header (`X-Agy-Bypass: 1` or `"true"`)**: always forwarded byte-for-byte to 9Router with reason `"bypass"` (header stripped before forwarding). The news copywriter (`news_copywriter.py`) uses this so news and discussion copy stay on Codex/9Router.
- **In-block queue wait (`AGY_QUEUE_WAIT_S=12`)**: inside an `agy` block, a request waits up to `AGY_QUEUE_WAIT_S` seconds for the account's `gap` or `busy` before going to 9Router.
- **Everything else**: ineligible requests, `agy` failures/timeouts (`AGY_TIMEOUT_S=45`), or any other path/method are forwarded to 9Router (`AGY_UPSTREAM_BASE=http://127.0.0.1:20128`) with header `X-Engine: 9router`.

- **Strict Gallery routing** applies when `gallery_new_labeler="agy"`. Studio verifies `agy_only_supported` on `GET /status` and sends `X-Agy-Only: 1` with `X-Agy-Wait-Gap: 1`.
  - `X-Agy-Wait-Gap: 1` allows a wait for the inter-call gap up to `AGY_QUEUE_WAIT_S` (12 s by default). Busy accounts and scheduled rest return immediately.
  - Temporary pacing, rate limits, error cooldowns, positive reserve floors, and scheduled rest leave photos pending for a later sweep. The photo's attempt count stays the same.
  - An explicit CLI account-quota error records a persistent cooldown marker. For scheduling or cooldown refusals, the gateway returns `429` with `error.code="quota"` when every enabled, unbanned account has that active marker or a fresh usage snapshot showing zero remaining quota in an active window. Studio sends the same image to `cx/gpt-6-luna` once through 9Router on that exact quota response.
  - Update the host gateway and deploy Studio before selecting `gallery_new_labeler="agy"`. Mode 2 uses the STB copywriter first and sends its own strict AGY fallback without the gap-wait header.
- **Upstream-first models (`AGY_UPSTREAM_FIRST_MODELS`, comma list)**: these ids go to 9Router FIRST. The 9Router answer is returned when it is a success, or a 400/401/403/404/413/422 whose body does not look like a quota error. On 429, any 5xx, or an error body containing quota/rate-limit/exhausted/usage-limit/limit-reached/no-active-credentials/insufficient, the gateway logs `upstream_failed_<status>` and runs the normal agy path; when agy cannot serve either, the ORIGINAL 9Router answer is returned (logged `upstream_first_no_agy:<why>`, no second forward). The bypass header still wins. Production value since 2026-12-10: `cx/gpt-6.2-sol[1m]` (Mobilerun only; owner: Mobilerun on Codex, agy only when Codex quota is out).

## 3. Phone runner

- **Host service (`/opt/phone_runner`, env `/etc/phone-runner.env`)**: uses `agy-gateway` since 2026-12-10 with `MOBILERUN_API_BASE=http://172.17.0.1:8097/v1`, `MOBILERUN_MODEL=cx/gpt-6.2-sol[1m]` (an id on the live `/v1/models`, used only by Mobilerun; `cx/gpt-6-luna` cannot drive Mobilerun because it does not emit Mobilerun's tool-call blocks, and `cx/gpt-6-luna[1m]` belongs to the Hermes combo; listed in the gateway's `AGY_UPSTREAM_FIRST_MODELS` so Mobilerun runs on Codex first and on agy only when Codex fails) and `MOBILERUN_TIMEOUT_SEC=240` (agy steps take 10-17 s each). Vision checks keep agy first (`FlashFast` id) with Codex fallback.
- **Vision checks (`phone_runner/vision_verify.py`)**: model chain `FlashFast` → `ag/gemini-3.8-flash-*` (dropped automatically when not on the live `/v1/models` list) → `cx/gpt-6-luna`, with 60 s per model and a 130 s gate budget. The gateway answers with `agy` when free, else forwards to 9Router with the same id. Claude and `My-Combo` ids are never used for vision.
- **Mobilerun agent steps**: use the same gateway; requests that are streamed or carry `tools`/`functions` go to 9Router (Codex). Only plain non-streaming chat calls can run on `agy`, and each `agy` call carries roughly 10k tokens of fixed CLI agent overhead (measured on the live gateway log 2026-12-10: minimum 10,121 tokens per call).
- **Deploy note**: `/opt/phone_runner` is **not** updated by the GitHub deploy; copy the repo's `phone_runner/` package to `/opt/phone_runner/phone_runner/` (see `phone_runner/README.md` deploy section), then run `systemctl restart phone-runner`.
- **Revert**: two options — (a) Emergency (gateway broken): set `MOBILERUN_API_BASE=http://localhost:20128/v1` and `MOBILERUN_MODEL=cx/gpt-6.2-sol` (9Router Codex directly; only the Plus account with weekly quota serves sol models). (b) Only once 9Router has Antigravity credentials again: set `MOBILERUN_API_BASE=http://localhost:20128/v1` and `MOBILERUN_MODEL=FlashFast`. For both options, edit `/etc/phone-runner.env` and run `systemctl restart phone-runner`.

## 4. Anti-ban and quota rules

| Rule | Env var(s) & default | Behavior |
|---|---|---|
| Concurrency | `AGY_MAX_CONCURRENCY=1` | 1 active `agy` call at a time per account |
| Random gap | `AGY_GAP_MIN_S=2`, `AGY_GAP_MAX_S=12` | Random 2–12 s pause after each call |
| Random break | `AGY_BREAK_EVERY_MIN=60`, `AGY_BREAK_EVERY_MAX=150`, `AGY_BREAK_MIN_S=300`, `AGY_BREAK_MAX_S=1200` | Random 5–20 min break every 60–150 calls |
| Five-hour floor | `AGY_FIVE_HOUR_FLOOR_PCT=10` | Stops using account when 5-hour remaining quota `< 10 %` (ignores snapshots > 3 h old) |
| Weekly pacing | `AGY_WEEKLY_FLOOR_PCT=10`, `AGY_WEEKLY_BURST_PCT=10`, `AGY_WEEKLY_WINDOW_S=604800` | Spreads weekly quota evenly over 7 days with a 10 % burst allowance |
| Error cooldown ladder | — | Consecutive errors trigger `0 s` → `2 min` → `10 min` → `30 min` cooldown |
| Quota cooldown | — | Quota exhaustion rests the account until `five_hour_reset_epoch` (fallback `+1 h` / `3600 s` if missing/past) |
| Banned | — | Stops using the account until a human clears it in state JSON |
| Quiet window | `AGY_QUIET_START=""`, `AGY_QUIET_END=""`, `AGY_TZ=Asia/Jakarta` | Optional `"HH:MM"` quiet window (disabled when empty) |
| Session blocks | `AGY_SESSION_MIN_H=2`, `AGY_SESSION_MAX_H=4`, `AGY_REST_MIN_H=0.5`, `AGY_REST_MAX_H=1.5`, `AGY_SESSIONS_STATE_PATH=/var/lib/agy-gateway/state/_sessions.json` | Alternates `agy` blocks (2–4 h) with 9Router/Codex rest blocks (0.5–1.5 h) |
| Daily sleep window | `AGY_SLEEP_ENABLED=1`, `AGY_SLEEP_MIN_H=5`, `AGY_SLEEP_MAX_H=7`, `AGY_SLEEP_START_EARLIEST=22:00`, `AGY_SLEEP_START_LATEST=02:00` | Per-account daily sleep (5–7 h starting 22:00–02:00 in `AGY_TZ`) |

## 5. Accounts

Use **dedicated** Antigravity accounts only — never reuse the coding executors' accounts (`main`, `akun2`–`akun5`).

Accounts are configured via `AGY_ACCOUNTS=name:HOME,...` (default `app1:/opt/agy-gateway/homes/app1`; names match `[A-Za-z0-9_-]{1,40}`). Each account has its own state file `<account>.json` in `AGY_STATE_DIR=/var/lib/agy-gateway/state`. Account selection is driven by `SessionScheduler` (`_sessions.json`): it runs human-like blocks (`agy` 2–4 h → Codex rest 0.5–1.5 h → next awake, available account with the oldest `last_block_end`), with a per-account daily sleep window (5–7 h starting between 22:00 and 02:00 WIB). Inside an `agy` block, requests wait up to `AGY_QUEUE_WAIT_S` (12 s) for the account rather than rotating per request.

To add a second account (e.g. `app2`):

```bash
mkdir -p /opt/agy-gateway/homes/app2
HOME=/opt/agy-gateway/homes/app2 /usr/local/bin/agy
# Sign in with /login over VNC, then exit agy
```

Then append `,app2:/opt/agy-gateway/homes/app2` to `AGY_ACCOUNTS` in `/etc/agy-gateway.env` and restart the service:

```bash
systemctl restart agy-gateway
```

## 6. Install / update

The GitHub Actions deploy workflow does **not** install or update `agy-gateway` — it is copied to the VPS by hand like `gemini-web-serve`.

```bash
# Copy service files to /opt/agy-gateway/ and systemd unit
cp deploy/agy-gateway/*.py /opt/agy-gateway/
cp deploy/agy-gateway/agy-gateway.service /etc/systemd/system/

# First-time setup: create env file from example and edit secrets/accounts
cp deploy/agy-gateway/agy-gateway.env.example /etc/agy-gateway.env
chmod 600 /etc/agy-gateway.env

systemctl daemon-reload
systemctl enable --now agy-gateway
systemctl status agy-gateway
```

## 7. Switch the app over

1. In the Studio UI, go to **Settings** and set **9Router base URL** to `http://172.17.0.1:8097/v1`.
2. In the app `.env` on the VPS, set:
   ```bash
   AGY_GATEWAY_STATUS_URL=http://172.17.0.1:8097/status
   ```
3. Recreate **all** containers (required after any `.env` edit):
   ```bash
   docker compose -f docker-compose.server.yml up -d --force-recreate
   ```

**Rollback:** change **9Router base URL** in Settings back to the old 9Router URL (`http://172.17.0.1:20128/v1`).

## 8. Monitoring

- **Status endpoint (`GET /status`)**: returns `{"model": ..., "accounts": {name: policy.status(), ...}, "sessions": {...}}`. Requires a bearer key from `AGY_GW_ALLOWED_KEYS`:
  ```bash
  curl -s -H "Authorization: Bearer <redacted>" http://172.17.0.1:8097/status | jq .
  ```
- **JSONL request log (`AGY_LOG_PATH=/var/log/agy-gateway/requests.jsonl`)**: records one JSON line per request including timestamp, path, `engine` (`agy`, `9router`, or `gateway` for `/health` and `/status`), `account` (name only, when `agy` was tried), `reason` (e.g. `ok`, `bypass`, refusal/fallback reason, or `""` for non-chat pass-through), status code, and latency.
- **Celery watchdog (`check-agy-gateway`)**: polls `AGY_GATEWAY_STATUS_URL` and alerts when any account is `banned` or in a long cooldown.

## 9. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| All requests go to 9Router | `AGY_ENABLED=0`, key not in `AGY_GW_ALLOWED_KEYS`, or every account refuses | Check `GET /status` and inspect `would_refuse` per account; verify `AGY_GW_ALLOWED_KEYS` |
| Account `banned` | `agy` returned a ban/suspension error | Account is disabled automatically; inspect logs, resolve/replace the account, then clear the banned flag in `<AGY_STATE_DIR>/<account>.json` and restart |
| `eligibility check failed: verify your account` | Google requires human verification on the account | Owner verifies the Google account in a browser (via VNC with `HOME=/opt/agy-gateway/homes/<name>`) |
| `agy usage empty` | Account is signed out or session expired | Re-login with `HOME=/opt/agy-gateway/homes/<name> /usr/local/bin/agy` and `/login` over VNC |
