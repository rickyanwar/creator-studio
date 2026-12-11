"""HTTP pass-through forwarder to upstream 9Router."""

from __future__ import annotations

import http.client
import json
import logging
import socket
import urllib.error
import urllib.request
from typing import Any, Iterable

log = logging.getLogger("agygw.forward")

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})

_DROP_REQ_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "host",
    "content-length",
    "accept-encoding",
    "x-agy-bypass",
    "x-agy-only",
})

_DROP_RESP_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "content-length",
})

_UPSTREAM_TIMEOUT_S = 300.0
_BAD_GATEWAY_BODY = json.dumps(
    {"error": {"message": "upstream unreachable", "type": "agy_gateway"}}
).encode("utf-8")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses as-is instead of following upstream redirects."""

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _iter_headers(headers: Any) -> Iterable[tuple[str, str]]:
    if headers is None:
        return ()
    if hasattr(headers, "items"):
        return headers.items()
    return headers


def connection_header_names(headers: Any) -> set[str]:
    """Return lowercase header names declared in Connection headers."""
    names: set[str] = set()
    for k, v in _iter_headers(headers):
        if k.lower() == "connection" and v:
            for item in str(v).split(","):
                tok = item.strip().lower()
                if tok:
                    names.add(tok)
    return names


def filter_headers(
    headers: Any,
    drop: frozenset[str],
) -> list[tuple[str, str]]:
    """Filter out headers in drop plus any headers named in Connection."""
    extra = connection_header_names(headers)
    out: list[tuple[str, str]] = []
    for k, v in _iter_headers(headers):
        kl = k.lower()
        if kl in drop or kl in extra:
            continue
        out.append((k, v))
    return out


def _filter_response_headers(headers: Any) -> list[tuple[str, str]]:
    return filter_headers(headers, _DROP_RESP_HEADERS)


def forward(
    method: str,
    path: str,
    query: str,
    headers: Any,
    body_bytes: bytes,
    cfg: Any,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Forward an HTTP request byte-for-byte to AGY_UPSTREAM_BASE."""
    base = str(cfg.upstream_base).rstrip("/")
    norm_path = path if path.startswith("/") else f"/{path}"
    url = f"{base}{norm_path}"
    if query:
        url = f"{url}?{query}"

    upper_method = method.upper()
    if body_bytes:
        data: bytes | None = body_bytes
    elif upper_method in ("POST", "PUT", "PATCH"):
        data = b""
    else:
        data = None

    req = urllib.request.Request(url, data=data, method=upper_method)
    for k, v in filter_headers(headers, _DROP_REQ_HEADERS):
        req.add_header(k, v)

    try:
        with _OPENER.open(req, timeout=_UPSTREAM_TIMEOUT_S) as resp:
            resp_headers = _filter_response_headers(resp.headers)
            resp_body = resp.read()
            return int(resp.status), resp_headers, resp_body
    except urllib.error.HTTPError as exc:
        try:
            resp_headers = _filter_response_headers(exc.headers) if exc.headers else []
            try:
                resp_body = exc.read()
            except (TimeoutError, socket.timeout, http.client.HTTPException, OSError) as read_exc:
                log.warning(
                    "upstream error body read failed method=%s path=%s status=%s: %s",
                    upper_method,
                    norm_path,
                    exc.code,
                    read_exc,
                )
                return 502, [("Content-Type", "application/json")], _BAD_GATEWAY_BODY
            return int(exc.code), resp_headers, resp_body
        finally:
            exc.close()
    except (
        urllib.error.URLError,
        TimeoutError,
        socket.timeout,
        http.client.HTTPException,
        OSError,
    ) as exc:
        log.warning("upstream forward error method=%s path=%s: %s", upper_method, norm_path, exc)
        return 502, [("Content-Type", "application/json")], _BAD_GATEWAY_BODY
