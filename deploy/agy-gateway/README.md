# agy-gateway

OpenAI-compatible host proxy for the VPS (`172.17.0.1:8097`) that routes
eligible app text and vision calls through a pool of dedicated Antigravity CLI
(`agy`) accounts first, and falls back to 9Router (`AGY_UPSTREAM_BASE`)
otherwise. Standard library only (Python 3.12, no pip dependencies).

## Routing rule

For `POST /v1/chat/completions`:

1. **Strict AGY-only header (`X-Agy-Only: 1` or `true`):** never forwards to
   9Router (`AGY_UPSTREAM_BASE`) and skips `AGY_UPSTREAM_FIRST_MODELS`
   handling.
   - Rejects unauthorized or missing bearer keys with `401`.
   - Rejects conflicting `X-Agy-Bypass: 1`/`true` headers with `400`.
   - Rejects bodies exceeding `AGY_MAX_BODY_BYTES` with `413`.
   - Validates JSON shape and `agy` eligibility (non-streaming, no tools,
     `n <= 1`, valid messages/images within `AGY_MAX_IMAGES`, model not
     `image`/`AGY_FORWARD_MODELS`) before AGY account selection, returning `400`
     on invalid or ineligible requests.
   - Runs `agy` using the ordinary `SessionScheduler` and `Policy` limits,
     declining immediately on `busy` or `gap` without waiting out
     `AGY_QUEUE_WAIT_S` by default, and returning the normal `200` OpenAI reply
     with `model: "agy/<model>"` and `X-Engine: agy` on success.
   - When `X-Agy-Wait-Gap: 1` is also set alongside `X-Agy-Only`, waits up to
     the bounded `AGY_QUEUE_WAIT_S` **only** for inter-call `gap` (returning
     `429` `error.code="gap_timeout"` if the wait expires without forwarding).
     `busy` (including after waiting out a gap), scheduled rest, quota, and all
     other failures remain immediate.
   - If `agy` cannot serve, returns an explicit non-2xx OpenAI-style error JSON
     without forwarding (`429` for pacing/busy/rate-limit/quota outcomes such as
     `busy`, `gap`, `gap_timeout`, `break`, `weekly_pace`, `rate_limit`, `quota`;
     `503` for scheduled rest or unavailable/failed `agy` such as `codex_block`,
     `all_unavailable`, `no_accounts`, `disabled`, `banned`, `cooldown`,
     `quiet`, `five_hour_floor`, `timeout`, `error`). Ambiguous `429` /
     `RESOURCE_EXHAUSTED` / rate-limit CLI failures return `429` with
     `error.code="rate_limit"` and trigger ordinary cooldown without persisting
     `quota_cooldown_until`. On scheduling or cooldown/floor/pace refusals
     (`codex_block`, `all_unavailable`, `cooldown`, `five_hour_floor`,
     `weekly_pace`), strict mode maps the error to `429` (`error.code="quota"`)
     when every enabled, unbanned account has confirmed quota exhaustion (an
     active `quota_cooldown_until` marker from an explicit quota runner error,
     or a fresh usage snapshot with active five-hour or weekly remaining
     `<= 0%`). Temporary pacing, ambiguous rate limits, error cooldowns,
     positive reserve floors, and stale/expired snapshots keep their normal
     non-quota codes so callers can distinguish pacing waits from actual quota
     exhaustion. Error responses never expose secrets, prompts, or raw
     provider errors.
2. **Bypass header:** if the request has `X-Agy-Bypass: 1` (or `true`) without
   `X-Agy-Only`, the header is stripped and the request is always forwarded to
   9Router (the news copywriter uses this so it stays on Codex).
3. If the caller's bearer key is in `AGY_GW_ALLOWED_KEYS`, the request is
   eligible (non-streaming, no `tools`/`functions`/`tool_choice`, `n <= 1`,
   text and data-URI images only within `AGY_MAX_IMAGES` and body size within
   `AGY_MAX_BODY_BYTES` — broken images and larger bodies are forwarded, model
   does not contain `"image"` and is not in `AGY_FORWARD_MODELS`), the current
   session block from `SessionScheduler` assigns an account `name` (using
   `Policy.availability()`), and `Policy.try_acquire()` succeeds for that
   account:
   - Runs `agy -p` once in a fresh temp folder under that account's `HOME`
     (inline images written to disk).
   - Returns an OpenAI-shaped JSON response with `model: "agy/<model>"` and
     response header `X-Engine: agy`.
4. Otherwise (currently in a Codex rest block, no eligible account available,
   pacing refuses `gap`/`break`/`busy`, or `agy` fails):
   - Forwards the original request byte-for-byte to 9Router
     (`AGY_UPSTREAM_BASE`) with response header `X-Engine: 9router`.
   - Never alternates to a different `agy` account on the same request.

Inside an `agy` block, if `Policy.try_acquire()` refuses with `gap` or `busy`, the request waits up to `AGY_QUEUE_WAIT_S` (default `12` s) before going to 9Router.

Every other path and HTTP method is forwarded to 9Router unchanged.

## Human-like usage blocks

Instead of alternating accounts or engines on every request, `SessionScheduler`
(`sessions.py`, persisted at `AGY_SESSIONS_STATE_PATH`) schedules work in
human-like multi-hour blocks:

- **Block cycle:**
  - Single account: `agy(app1) 2-4 h → Codex rest 0.5-1.5 h → agy(app1) 2-4 h → ...` (`AGY_SESSION_MIN_H=2`, `AGY_SESSION_MAX_H=4`, `AGY_REST_MIN_H=0.5`, `AGY_REST_MAX_H=1.5`)
  - Multiple accounts: `agy(app1) 2-4 h → Codex rest 0.5-1.5 h → agy(app2) 2-4 h → Codex rest → ...` (always picking the awake, available account with the oldest `last_block_end`).
- **Mid-block interruption:** if the active account becomes unavailable (banned,
  cooldown, floor, or enters sleep) during its block, the scheduler ends that
  block immediately and enters a Codex rest block (`0.5-1.5 h`) rather than
  switching accounts right away.
- **All accounts unavailable:** enters a short Codex block (`10-30 min`) before
  re-checking account availability.
- **Per-account sleep window:** when `AGY_SLEEP_ENABLED=1`, each account draws
  one daily sleep window (`AGY_SLEEP_MIN_H=5` to `AGY_SLEEP_MAX_H=7` h, starting
  between `AGY_SLEEP_START_EARLIEST=22:00` and `AGY_SLEEP_START_LATEST=02:00` in
  `AGY_TZ` / WIB). Windows starting before midnight remain active past midnight
  until they end, an account is never chosen while sleeping, and any newly
  started `agy` block is capped to end no later than that account's next sleep
  start.

## Anti-ban rules

Each account has its own independent `Policy` and state file
(`/var/lib/agy-gateway/state/<name>.json`):

| Rule | Default | Behaviour |
|---|---|---|
| Concurrency | `1` (`AGY_MAX_CONCURRENCY`) | At most one `agy` call in flight per account; extra calls refuse with `busy` |
| Post-call gap | `2-12 s` (`AGY_GAP_MIN_S` / `AGY_GAP_MAX_S`) | Random wait after every call before the next call |
| Random breaks | `5-20 min` every `60-150` ok calls | Pauses traffic (`break`) for `AGY_BREAK_MIN_S..AGY_BREAK_MAX_S` |
| Quiet window | Off (`AGY_QUIET_START` / `AGY_QUIET_END`) | Optional `HH:MM` window in `AGY_TZ` (supports crossing midnight) |
| 5-hour floor | `10%` (`AGY_FIVE_HOUR_FLOOR_PCT`) | Refuses (`five_hour_floor`) if 5-hour remaining falls below floor |
| Weekly pacing | `10%` floor + `10%` burst / `7 d` | Spreads weekly budget linearly (`used <= elapsed * (100 - floor) + burst`) |
| Stale snapshot | `> 3 h` | Usage snapshots older than 3 hours are ignored for quota rules |
| Error ladder | `0 / 2 min / 10 min / 30 min` | Consecutive `error`/`timeout` outcomes trigger 0 s, 120 s, 600 s, 1800 s cooldown; reset on `ok` |
| Quota cooldown | Until 5 h reset (or `+1 h`) | `quota` and `rate_limit` outcomes rest until `five_hour_reset_epoch` (or `now + 3600 s`); only confirmed `quota` persists `quota_cooldown_until` |
| Ban latch | Manual clear required | `banned` outcome latches `banned=true` in `<name>.json` until cleared by an operator |

## Install

Run on the VPS host as `root`:

```bash
# 1. Copy gateway files
mkdir -p /opt/agy-gateway
cp -r deploy/agy-gateway/* /opt/agy-gateway/

# 2. Create state, log, and account home directories
mkdir -p /var/lib/agy-gateway/state /var/log/agy-gateway /opt/agy-gateway/homes/app1

# 3. Create environment file (fill in AGY_GW_ALLOWED_KEYS)
cp /opt/agy-gateway/agy-gateway.env.example /etc/agy-gateway.env
chmod 600 /etc/agy-gateway.env

# 4. Install and start systemd service
cp /opt/agy-gateway/agy-gateway.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now agy-gateway
```

## Signing in each account

Sign in each dedicated Antigravity account inside its isolated profile `HOME`
before enabling traffic:

```bash
HOME=/opt/agy-gateway/homes/app1 agy
# Inside the CLI, run:
/login
```

Verify quota visibility from that profile:

```bash
HOME=/opt/agy-gateway/homes/app1 agy usage
```

## Add a second account

1. Create its isolated `HOME` directory and sign in:
   ```bash
   mkdir -p /opt/agy-gateway/homes/app2
   HOME=/opt/agy-gateway/homes/app2 agy
   # Inside the CLI, run: /login
   ```
2. Add it to `AGY_ACCOUNTS` in `/etc/agy-gateway.env`:
   ```env
   AGY_ACCOUNTS=app1:/opt/agy-gateway/homes/app1,app2:/opt/agy-gateway/homes/app2
   ```
3. Restart the service so the new account joins the pool:
   ```bash
   systemctl restart agy-gateway
   ```

## Status check

```bash
curl -s -H "Authorization: Bearer <key>" http://172.17.0.1:8097/status
```

The JSON response returns `model`, `agy_only_supported` (`true`), `accounts`
(keyed by account name, e.g. `"accounts": {"app1": {...}, "app2": {...}}`), and
`sessions` (`SessionScheduler` state). Each account reports `enabled`, `banned`,
`banned_at`, `banned_reason`, `cooldown_until`, `break_until`,
`next_allowed_at`, `in_flight`, `consecutive_errors`, `calls_since_break`,
`break_after`, `quota`, `today_date`, `today`, and `would_refuse` (`"ok"` if
ready, otherwise the active refusal reason).

## Rollout

Update and verify the host-managed `agy-gateway` service first — the Studio
Docker deploy is separate:

1. Deploy the updated files to `/opt/agy-gateway`, restart `agy-gateway`, and
   verify that an authorized `GET /status` returns `"agy_only_supported": true`.
2. Deploy Studio afterward. If Studio sees an older gateway without
   `"agy_only_supported": true`, it skips the strict `X-Agy-Only: 1` `POST`
   and immediately uses its emergency fallback path.

## Clearing a ban flag

If an account hits a `banned` outcome, that account latches `banned=true` and
is skipped until manually cleared:

```bash
systemctl stop agy-gateway
# Edit /var/lib/agy-gateway/state/<name>.json and set "banned": false
systemctl start agy-gateway
```

## Rollback

Point the app's 9Router `base_url` setting back to 9Router directly (or set
`AGY_ENABLED=0` in `/etc/agy-gateway.env` and `systemctl restart agy-gateway`
to force pass-through to 9Router without changing the app setting).
