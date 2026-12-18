"""Model order for the Pinterest archive options (owner 2026-12-19): ChatGPT on the STB box, then agy, then Codex via 9Router."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

_TIMEOUT_S = 120.0
_BUSY_RETRY_S = 20
_MAX_TOKENS = 4000


def _ask_chatgpt(prompt: str, image_url: str | None) -> str:
    from app.services.stb_copywriter import StbCopywriterUnavailable, generate_stb_copy, get_stb_copywriter_endpoint

    endpoint = get_stb_copywriter_endpoint()
    if endpoint is None:
        raise StbCopywriterUnavailable("not_configured")
    try:
        return generate_stb_copy(endpoint, prompt, image_url=image_url, read_timeout_s=_TIMEOUT_S)
    except StbCopywriterUnavailable as exc:
        if exc.kind != "busy":
            raise
    time.sleep(_BUSY_RETRY_S)
    return generate_stb_copy(endpoint, prompt, image_url=image_url, read_timeout_s=_TIMEOUT_S)


def _content(prompt: str, image_url: str | None) -> str | list[dict]:
    if not image_url:
        return prompt
    return [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": image_url}}]


def _ask_agy(prompt: str, image_url: str | None) -> str:
    from app.services.ai_caption import call_agy_only

    return call_agy_only(_content(prompt, image_url), timeout=_TIMEOUT_S, max_tokens=_MAX_TOKENS, wait_for_gap=True)


def _ask_codex(prompt: str, image_url: str | None) -> str:
    from app.services.ai_caption import call_router_model
    from app.services.nine_router import CODEX_FALLBACK_MODEL

    return call_router_model(
        _content(prompt, image_url), CODEX_FALLBACK_MODEL, timeout=_TIMEOUT_S, bypass_agy=True, max_tokens=_MAX_TOKENS,
    )


def answers(
    prompt: str, parse: Callable[[str], T], *, context: str, image_url: str | None = None, fanpage_id: int | None = None,
) -> Iterator[tuple[str, T]]:
    """(provider, parsed answer) from each model that gives a usable one, in the owner's order.

    `parse` raises ValueError for an unusable reply. Take one item for a fallback chain, two for a second opinion.
    """
    from app.services.ai_caption import log_ai_copy_event

    for provider, ask in (("chatgpt_stb", _ask_chatgpt), ("agy", _ask_agy), ("codex", _ask_codex)):
        start, parsed, error = time.monotonic(), None, None
        try:
            parsed = parse(ask(prompt, image_url))
        except Exception as exc:
            error = getattr(exc, "kind", None) or type(exc).__name__
            logger.warning("%s: %s gave no usable answer (%s)", context, provider, error)
        log_ai_copy_event(
            context=context, fanpage_id=fanpage_id, article_id=None, outcome="fallback" if error else "success",
            models_tried=[provider], final_provider=None if error else provider, error_message=error,
            latency_ms=int((time.monotonic() - start) * 1000),
        )
        if error is None:
            yield provider, parsed
