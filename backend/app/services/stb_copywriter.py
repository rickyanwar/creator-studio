"""Private OpenAI-compatible HTTP client for the STB Mode 2 copywriter pilot."""

from dataclasses import dataclass, field
import logging
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import SecretStr

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

STB_COPYWRITER_MODEL = "auto"
_CONNECT_TIMEOUT_S = 3.0
_READ_TIMEOUT_S = 30.0
_ALLOWED_SCHEMES = frozenset({"http", "https"})


class StbCopywriterUnavailable(Exception):
    """Sanitized failure raised when the STB copywriter is misconfigured or unavailable."""

    def __init__(self, kind: str, reason: str = "") -> None:
        self.kind = kind
        self.reason = reason or kind
        super().__init__(self.reason)


@dataclass(frozen=True)
class StbCopywriterEndpoint:
    """Immutable configured STB copywriter endpoint that protects its credential."""

    url: str
    api_key: SecretStr = field(repr=False)

    def __repr__(self) -> str:
        return f"StbCopywriterEndpoint(url={self.url!r}, api_key='***')"


def _extract_secret(value: SecretStr | str | None) -> str:
    if isinstance(value, SecretStr):
        return value.get_secret_value().strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def _validate_httpx_url(url: str, message: str) -> None:
    try:
        httpx.URL(url)
    except httpx.InvalidURL:
        raise StbCopywriterUnavailable("invalid_url", message) from None


def _validate_ascii_secret(secret: str, message: str) -> None:
    try:
        secret.encode("ascii")
    except UnicodeEncodeError:
        raise StbCopywriterUnavailable("invalid_credentials", message) from None


def _normalize_endpoint_url(raw_url: str) -> str:
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL is invalid")
    if "?" in candidate or "#" in candidate:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL must not include query or fragment")

    try:
        parsed = urlsplit(candidate)
    except ValueError:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL is invalid") from None

    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL must use http or https")

    if (
        not parsed.netloc
        or "@" in parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL must not contain credentials")

    if parsed.query or parsed.fragment:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL must not include query or fragment")

    try:
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL has an invalid port") from None

    if not host or parsed.netloc.endswith(":"):
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL must include a valid host")

    if "//" in parsed.path:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL path is invalid")

    clean_path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    if clean_path == "":
        target_path = "/v1/chat/completions"
    elif clean_path == "/v1" or clean_path.endswith("/v1"):
        target_path = f"{clean_path}/chat/completions"
    else:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter base URL path is invalid")

    formatted_host = f"[{host}]" if ":" in host else host
    netloc = f"{formatted_host}:{port}" if port is not None else formatted_host
    normalized = urlunsplit((scheme, netloc, target_path, "", ""))
    _validate_httpx_url(normalized, "STB copywriter base URL is invalid")
    return normalized


def get_stb_copywriter_endpoint(settings: Settings | None = None) -> StbCopywriterEndpoint | None:
    """Return the validated STB copywriter endpoint, or None if not opted in."""
    cfg = settings if settings is not None else get_settings()
    raw_url = (getattr(cfg, "stb_copywriter_base_url", "") or "").strip()
    secret = _extract_secret(getattr(cfg, "stb_copywriter_api_key", None))
    if not raw_url or not secret:
        return None

    normalized_url = _normalize_endpoint_url(raw_url)
    _validate_ascii_secret(secret, "STB copywriter API key is invalid")
    return StbCopywriterEndpoint(url=normalized_url, api_key=SecretStr(secret))


def _extract_assistant_content(payload: object) -> str:
    if not isinstance(payload, dict):
        logger.warning("STB copywriter returned malformed reply")
        raise StbCopywriterUnavailable("malformed_response", "STB copywriter returned a malformed reply")

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        logger.warning("STB copywriter returned malformed reply")
        raise StbCopywriterUnavailable("malformed_response", "STB copywriter returned a malformed reply")

    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        logger.warning("STB copywriter returned malformed reply")
        raise StbCopywriterUnavailable("malformed_response", "STB copywriter returned a malformed reply")

    message = first_choice.get("message")
    if not isinstance(message, dict):
        logger.warning("STB copywriter returned malformed reply")
        raise StbCopywriterUnavailable("malformed_response", "STB copywriter returned a malformed reply")

    content = message.get("content")
    if not isinstance(content, str):
        logger.warning("STB copywriter returned malformed reply")
        raise StbCopywriterUnavailable("malformed_response", "STB copywriter returned a malformed reply")

    stripped = content.strip()
    if not stripped:
        logger.warning("STB copywriter returned empty content")
        raise StbCopywriterUnavailable("empty_response", "STB copywriter returned empty content")

    return stripped


def generate_stb_copy(
    endpoint: StbCopywriterEndpoint,
    prompt: str,
    *,
    image_url: str | None = None,
    read_timeout_s: float = _READ_TIMEOUT_S,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Send a single non-retrying chat completion request to the STB copywriter, with a photo (data URI) if given."""
    if not isinstance(endpoint, StbCopywriterEndpoint) or not endpoint.url:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter endpoint is invalid")
    _validate_httpx_url(endpoint.url, "STB copywriter endpoint URL is invalid")
    secret = _extract_secret(endpoint.api_key)
    if not secret:
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter endpoint credentials are missing")
    _validate_ascii_secret(secret, "STB copywriter endpoint credentials are invalid")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")

    timeout = httpx.Timeout(read_timeout_s, connect=_CONNECT_TIMEOUT_S, read=read_timeout_s)
    client_kwargs: dict = {
        "timeout": timeout,
        "follow_redirects": False,
        "trust_env": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    headers = {"Authorization": f"Bearer {secret}"}
    content: str | list[dict] = prompt
    if image_url:
        content = [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": image_url}}]
    payload = {
        "model": STB_COPYWRITER_MODEL,
        "messages": [{"role": "user", "content": content}],
    }

    try:
        with httpx.Client(**client_kwargs) as client:
            response = client.post(endpoint.url, headers=headers, json=payload)
    except httpx.TimeoutException:
        logger.warning("STB copywriter request timed out")
        raise StbCopywriterUnavailable("timeout", "STB copywriter request timed out") from None
    except httpx.InvalidURL:
        logger.warning("STB copywriter endpoint URL is invalid")
        raise StbCopywriterUnavailable("invalid_url", "STB copywriter endpoint URL is invalid") from None
    except UnicodeEncodeError:
        logger.warning("STB copywriter endpoint credentials are invalid")
        raise StbCopywriterUnavailable("invalid_credentials", "STB copywriter endpoint credentials are invalid") from None
    except httpx.RequestError:
        logger.warning("STB copywriter transport unavailable")
        raise StbCopywriterUnavailable("unavailable", "STB copywriter transport unavailable") from None

    if response.status_code == 429:
        logger.warning("STB copywriter busy (HTTP 429)")
        raise StbCopywriterUnavailable("busy", "STB copywriter is busy (HTTP 429)")

    if response.status_code != 200:
        logger.warning("STB copywriter returned HTTP %d", response.status_code)
        kind = "unavailable" if 500 <= response.status_code < 600 else "http_error"
        raise StbCopywriterUnavailable(kind, f"STB copywriter returned HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError:
        logger.warning("STB copywriter returned invalid JSON")
        raise StbCopywriterUnavailable("malformed_response", "STB copywriter returned invalid JSON") from None

    return _extract_assistant_content(data)
