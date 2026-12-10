"""OpenAI chat-completion request eligibility check and agy prompt builder."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_INLINE_PROMPT_CHARS = 100_000
_OFFLOAD_PROMPT = (
    "Read the file request.md in the current folder and follow it exactly. "
    "It is the complete request."
)

_MIME_TO_EXT: dict[str, str] = {
    "jpeg": "jpg",
    "jpg": "jpg",
    "png": "png",
    "webp": "webp",
    "gif": "gif",
}

_ROLE_LABELS: dict[str, str] = {
    "system": "SYSTEM",
    "developer": "SYSTEM",
    "user": "USER",
    "assistant": "ASSISTANT",
}

_JSON_WORD_RE = re.compile(r"\bjson\b", re.IGNORECASE)

_PROMPT_TEMPLATE = """\
You are a stateless completion backend behind an API. The conversation below is the complete request.

Rules:
- Reply with only the assistant message that the conversation asks for. No preamble, no explanation, no sign-off.
- If the request asks for JSON, output only valid JSON, with no markdown fences.
- Use only the information in the conversation and the attached images. If something is not visible or not stated, say so as the request instructs; never guess names, numbers or facts.
- Do not create, edit or delete files. Do not run commands. The only files you may open are the image files listed below.
{IMAGES_LINE}

=== CONVERSATION ===
{TRANSCRIPT}
=== END OF CONVERSATION ===

Now write the assistant's reply."""


@dataclass(frozen=True)
class AgyJob:
    prompt: str
    image_files: list[str]
    wants_json: bool


def _normalize_forward_models(cfg: Any) -> set[str]:
    raw = getattr(cfg, "forward_models", ())
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = raw or ()
    return {str(item).strip() for item in items if str(item).strip()}


def _parse_data_image_uri(url: str) -> tuple[str | None, str | None, str]:
    """Parse a data:image/*;base64,... URI without decoding payload bytes."""
    if not url.startswith("data:image/"):
        return None, None, "non_data_image_url"
    if "," not in url:
        return None, None, "invalid_image_url"
    header, payload = url.split(",", 1)
    rest = header[len("data:image/"):]
    parts = [p.strip().lower() for p in rest.split(";")]
    mime_sub = parts[0] if parts else ""
    params = parts[1:]
    if "base64" not in params:
        return None, None, "non_base64_image_url"
    ext = _MIME_TO_EXT.get(mime_sub, "bin")
    if ext == "bin":
        return "bin", None, "unsupported_image_type"
    return ext, payload, "ok"


def _decode_base64_image(payload: str) -> bytes:
    cleaned = re.sub(r"\s+", "", payload)
    if not cleaned:
        raise ValueError("empty image payload")
    try:
        return base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"invalid base64 image payload: {exc}") from exc


def count_request_images(body: dict[str, Any] | None) -> int:
    """Count image_url parts in a parsed chat completion body."""
    if not isinstance(body, dict):
        return 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    count = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    count += 1
    return count


def is_eligible(body: dict[str, Any], cfg: Any) -> tuple[bool, str]:
    """Return (True, 'ok') when the chat completion request can run on agy."""
    if not isinstance(body, dict):
        return False, "invalid_body"
    if body.get("stream"):
        return False, "stream"
    for key in ("tools", "functions", "tool_choice"):
        if body.get(key) is not None:
            return False, key

    n = body.get("n")
    if isinstance(n, bool) or (n is not None and n != 1):
        return False, "n"

    model = body.get("model")
    if model is not None:
        if not isinstance(model, str):
            return False, "invalid_model"
        if "image" in model.lower():
            return False, "image_model"
        if model.strip() in _normalize_forward_models(cfg):
            return False, "forward_model"

    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) == 0:
        return False, "no_messages"

    max_images = int(getattr(cfg, "max_images", 6))
    image_count = 0

    for msg in messages:
        if not isinstance(msg, dict):
            return False, "invalid_message"
        content = msg.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list):
            return False, "invalid_content"
        for part in content:
            if not isinstance(part, dict):
                return False, "invalid_part"
            ptype = part.get("type")
            if ptype == "text":
                txt = part.get("text")
                if txt is not None and not isinstance(txt, str):
                    return False, "invalid_text_part"
            elif ptype == "image_url":
                img_obj = part.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else None
                if not isinstance(url, str) or not url.startswith("data:image/"):
                    return False, "non_data_image_url"
                ext, payload, reason = _parse_data_image_uri(url)
                if ext is None or ext == "bin" or payload is None:
                    return False, reason
                try:
                    _decode_base64_image(payload)
                except (binascii.Error, ValueError):
                    return False, "bad_image"
                image_count += 1
                if image_count > max_images:
                    return False, "too_many_images"
            else:
                return False, "unsupported_part_type"

    return True, "ok"


def build_job(body: dict[str, Any], workdir: Path) -> AgyJob:
    """Decode embedded images into workdir and build the stateless agy prompt."""
    work_path = Path(workdir)
    work_path.mkdir(parents=True, exist_ok=True)

    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) == 0:
        raise ValueError("messages must be a non-empty list")

    image_files: list[str] = []
    transcript_blocks: list[str] = []
    last_system_text = ""
    last_user_text = ""

    for msg in messages:
        if not isinstance(msg, dict):
            raise ValueError("each message must be an object")
        role = str(msg.get("role") or "user").lower()
        label = _ROLE_LABELS.get(role, role.upper())
        content = msg.get("content")

        lines: list[str] = []
        text_parts: list[str] = []

        if content is None:
            pass
        elif isinstance(content, str):
            lines.append(content)
            text_parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    raise ValueError("each content part must be an object")
                ptype = part.get("type")
                if ptype == "text":
                    txt = part.get("text")
                    if txt is not None:
                        if not isinstance(txt, str):
                            raise ValueError("text part must be a string")
                        if txt != "":
                            lines.append(txt)
                            text_parts.append(txt)
                elif ptype == "image_url":
                    img_obj = part.get("image_url")
                    url = img_obj.get("url") if isinstance(img_obj, dict) else None
                    if not isinstance(url, str):
                        raise ValueError("image_url must contain a url string")
                    ext, payload_b64, reason = _parse_data_image_uri(url)
                    if ext is None or ext == "bin" or payload_b64 is None:
                        raise ValueError(f"ineligible image url: {reason}")
                    raw_bytes = _decode_base64_image(payload_b64)
                    filename = f"img_{len(image_files) + 1}.{ext}"
                    (work_path / filename).write_bytes(raw_bytes)
                    image_files.append(filename)
                    lines.append(f"(image: {filename})")
                else:
                    raise ValueError(f"unsupported content part type: {ptype}")
        else:
            raise ValueError("message content must be a string, list, or null")

        msg_text = "\n".join(text_parts)
        if role in ("system", "developer"):
            last_system_text = msg_text
        elif role == "user":
            last_user_text = msg_text

        msg_body = "\n".join(lines)
        transcript_blocks.append(f"[{label}]\n{msg_body}" if msg_body else f"[{label}]")

    if image_files:
        images_line = (
            "- Attached image files in the current folder, in the order they appear "
            f"in the conversation: {', '.join(image_files)}. "
            "Open and look at every one of them before answering."
        )
    else:
        images_line = "- There are no attached images."

    prompt = _PROMPT_TEMPLATE.format(
        IMAGES_LINE=images_line,
        TRANSCRIPT="\n\n".join(transcript_blocks),
    )

    rf = body.get("response_format")
    rf_wants_json = isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema")
    text_wants_json = bool(
        _JSON_WORD_RE.search(last_user_text) or _JSON_WORD_RE.search(last_system_text)
    )
    wants_json = rf_wants_json or text_wants_json

    if len(prompt) > MAX_INLINE_PROMPT_CHARS or len(prompt.encode("utf-8")) > MAX_INLINE_PROMPT_CHARS:
        (work_path / "request.md").write_text(prompt, encoding="utf-8")
        prompt = _OFFLOAD_PROMPT

    return AgyJob(prompt=prompt, image_files=image_files, wants_json=wants_json)
