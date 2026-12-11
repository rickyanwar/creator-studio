# STB ChatGPT2API Pilot Pacing

This directory contains the opt-in four-slot wave pacing middleware (`pacing.py`), ASGI entrypoint wiring (`stb_pilot.py`), standalone Docker Compose override (`compose.pacing.yaml`), and offline unit tests (`test_pacing.py`) for the `gateway` service.

Deployment is not part of this change; these files are staged here for manual rollout and verification on the gateway host.

## Inter-Wave Pacing Behavior

`RequestPacer` wraps only HTTP `POST` requests whose path starts with `/v1/`. All `GET`, `OPTIONS`, non-`/v1/` `POST` requests, and non-HTTP scopes pass straight through without queuing or buffering. Request bodies and streaming responses are forwarded unbuffered without payload modification.

1. **Wave admission:** Up to `PILOT_MAX_CONCURRENT_REQUESTS` (default `1`, override `4`) in-flight requests may enter the same wave. Once a wave reaches `max_concurrency` admissions, admission closes for that wave; a full wave is never refilled as individual members finish.
2. **Wave drain & inter-wave cooldown:** A wave drains only when all active responses in that wave (including streaming bodies) terminate. If any request in the wave finished with a status other than HTTP `401` or `403` (including upstream exceptions without a status), the gateway waits `PILOT_MIN_REQUEST_GAP_SECONDS` (`8` seconds) after the wave drains before opening the next wave. A wave consisting exclusively of HTTP `401` and/or `403` imposes no ordinary cooldown.
3. **Upstream HTTP 429 handling:** Observing an upstream HTTP `429` response closes admission for the current wave immediately (already in-flight requests in the wave may still finish) and applies its `Retry-After` header (integer seconds or HTTP-date) as a shared absolute cooldown (`max` with any existing cooldown and post-drain `interval_seconds`).
4. **Pinned v3.2.11 pre-response text 429 shim:** In the pinned `v3.2.11` upstream release (`services/log_service.py`), `LoggedCall.run` wraps pre-response text failures (non-streaming handler errors and pre-first-chunk stream failures) through `_protocol_error_response(..., 502, sse)` and drops `Retry-After`. To support the installed release without modifying the upstream tarball or image, `stb_pilot.py` installs `install_upstream_429_shim()` at runtime: account-scoped `UpstreamHTTPError` exceptions with `status_code == 429` on OpenAI text routes are returned as a sanitized OpenAI-style HTTP `429` (without raw upstream body text) with `Retry-After` preserved when positive, allowing `RequestPacer` to observe the upstream `429`. All other exceptions, non-account scopes, and non-OpenAI routes preserve the original response builder.
5. **Bounded FIFO queue & early rejection:** Requests that cannot enter an active wave wait in strict FIFO order, bounded by `PILOT_MAX_QUEUED_REQUESTS` (default `16`) and `PILOT_MAX_QUEUE_WAIT_SECONDS` (`12` seconds). Immediately admitted requests do not consume pending capacity. If queue capacity is full, a waiter's deadline expires, or an observed cooldown makes an individual deadline impossible (either on arrival or while waiting), the gateway rejects immediately with local HTTP `429` (`{"error": {"type": "rate_limit_error", "message": "The pilot gateway is busy."}}` and integer `Retry-After >= 1`). Cancelled waiters and active requests release pending/active capacity without leaking slots.

## Opt-In Configuration & Compose Merge

`stb_pilot.py` reads the existing required variables (`PILOT_MIN_REQUEST_GAP_SECONDS`, `PILOT_MAX_QUEUE_WAIT_SECONDS`) plus two optional variables:

- `PILOT_MAX_CONCURRENT_REQUESTS` (default `"1"`)
- `PILOT_MAX_QUEUED_REQUESTS` (default `"16"`)

When `PILOT_MAX_CONCURRENT_REQUESTS` is omitted, `RequestPacer` defaults to single-slot pacing (`max_concurrency=1`, `max_pending=16`).

`compose.pacing.yaml` is a standalone Compose override targeting the existing `gateway` service (`concurrency=4`, `pending=16`, `gap=8`, `wait=12`) while preserving the baseline `compose.yaml` pinned image, `--pull never` workflow, `env_file`, private loopback port binding (`127.0.0.1:6380:8080`), `HOME`/`TZ`/`CHATGPT2API_THREAD_TOKENS`, and `./oauth_login_service.py` mount.

### Staging Files & Applying the Override

Run these steps in the gateway deployment directory on the STB host (the directory containing `compose.yaml` and, if present, the standard English dashboard file `compose.override.yaml`):

1. **Back up both existing baseline files** before overwriting them so rollback can restore both:
   ```bash
   cp pacing.py pacing.py.bak
   cp stb_pilot.py stb_pilot.py.bak
   ```
2. **Copy the new files to exact deployment directory paths** alongside `compose.yaml`:
   - `./pacing.py` (bind-mounted read-only to `/opt/chatgpt2api/pacing.py:ro`)
   - `./stb_pilot.py` (bind-mounted read-only to `/opt/chatgpt2api/stb_pilot.py:ro`)
   - `./compose.pacing.yaml` (optional Compose override applied after `compose.yaml` and any `compose.override.yaml`)
3. **Apply the override** targeting the existing `stb-chatgpt2api` Compose project without pulling images (preserving the pinned image digest and private bind):
   - **With** the existing standard English file `compose.override.yaml` (explicitly include `-f compose.override.yaml`, because Compose skips auto-loading `compose.override.yaml` whenever `-f` is specified):
     ```bash
     docker compose -p stb-chatgpt2api -f compose.yaml -f compose.override.yaml -f compose.pacing.yaml up -d --pull never --force-recreate gateway
     ```
   - **Without** `compose.override.yaml`:
     ```bash
     docker compose -p stb-chatgpt2api -f compose.yaml -f compose.pacing.yaml up -d --pull never --force-recreate gateway
     ```

Docker Compose merges `environment` keys across files and deduplicates `volumes` by container destination (`/opt/chatgpt2api/pacing.py` and `/opt/chatgpt2api/stb_pilot.py`), leaving `./oauth_login_service.py`, `./data`, and any `compose.override.yaml` English UI overlay mounts intact.

## Private Tunnel & Network Exposure

`compose.pacing.yaml` adds no `ports:` and no credentials. The baseline `gateway` service remains bound strictly to private loopback (`127.0.0.1:6380:8080`).

The current smoke-test tunnel ends on Mac/VPS loopback (`127.0.0.1`), which is **not** reachable from inside the Studio Docker worker container. That worker-reachable network path remains to be provisioned and verified before enabling the Studio backend pilot settings.

## Rollback

To roll back cleanly to the baseline single-slot pacer while preserving the pinned image and private loopback bind:

1. Restore **both** backed-up baseline files in the gateway deployment directory:
   ```bash
   cp pacing.py.bak pacing.py
   cp stb_pilot.py.bak stb_pilot.py
   ```
2. Recreate the `gateway` container under project `stb-chatgpt2api` **without** `-f compose.pacing.yaml` and without pulling:
   - **With** `compose.override.yaml`:
     ```bash
     docker compose -p stb-chatgpt2api -f compose.yaml -f compose.override.yaml up -d --pull never --force-recreate gateway
     ```
   - **Without** `compose.override.yaml`:
     ```bash
     docker compose -p stb-chatgpt2api -f compose.yaml up -d --pull never --force-recreate gateway
     ```

This ensures both the old single-lock code and baseline environment settings (`PILOT_MIN_REQUEST_GAP_SECONDS=8`, `PILOT_MAX_QUEUE_WAIT_SECONDS=12`, without `PILOT_MAX_CONCURRENT_REQUESTS` or `PILOT_MAX_QUEUED_REQUESTS`) are restored.

## Local Unit Tests

Run the offline ASGI unit tests from the repository root:

```bash
python3 -m unittest discover -s deploy/stb-chatgpt2api -p test_pacing.py -v
```
