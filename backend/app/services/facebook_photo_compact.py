"""Decode Router compact Facebook reader payloads into synthetic HTML for existing validators."""

from __future__ import annotations

import html
import json

from bs4 import BeautifulSoup

COMPACT_POST_FORMAT = "facebook-compact-post"
COMPACT_GRID_FORMAT = "facebook-compact-grid"
COMPACT_FORMATS = frozenset({COMPACT_POST_FORMAT, COMPACT_GRID_FORMAT})
COMPACT_RESULT_ELEMENT_ID = "studio-compact-reader-result"
MAX_COMPACT_CONTENT_CHARS = 512 * 1024


def _extract_compact_payload(raw_html: str) -> dict | None:
    """Extract and validate the single JSON object inside `#studio-compact-reader-result`."""
    if not isinstance(raw_html, str) or not raw_html.strip() or len(raw_html) > MAX_COMPACT_CONTENT_CHARS:
        return None
    if COMPACT_RESULT_ELEMENT_ID not in raw_html:
        return None

    soup = BeautifulSoup(raw_html, "lxml")
    pre_matches = soup.find_all("pre", id=COMPACT_RESULT_ELEMENT_ID)
    id_matches = soup.find_all(id=COMPACT_RESULT_ELEMENT_ID)
    if len(pre_matches) != 1 or len(id_matches) != 1:
        return None

    raw_json = pre_matches[0].get_text()
    if not isinstance(raw_json, str) or not raw_json.strip():
        return None
    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError, RecursionError):
        return None

    if not isinstance(data, dict) or "error" in data:
        return None
    return data


def _optional_str(data: dict, key: str) -> tuple[bool, str | None]:
    value = data.get(key)
    if value is None:
        return True, None
    if isinstance(value, str):
        return True, value
    return False, None


def _safe_script_json(payload: object) -> str:
    return json.dumps(payload).replace("<", r"\u003c")


def decode_compact_post_html(raw_html: str) -> str:
    """Convert a `facebook-compact-post` envelope into synthetic HTML for `parse_photo_engagement`."""
    data = _extract_compact_payload(raw_html)
    if data is None:
        return ""

    ok_title, title = _optional_str(data, "title")
    ok_canonical, canonical = _optional_str(data, "canonical")
    ok_og_url, og_url = _optional_str(data, "og_url")
    ok_og_image, og_image = _optional_str(data, "og_image")
    if not (ok_title and ok_canonical and ok_og_url and ok_og_image):
        return ""

    canonical_clean = canonical.strip() if canonical else ""
    og_url_clean = og_url.strip() if og_url else ""
    if not (canonical_clean or og_url_clean):
        return ""

    payload = data.get("payload")
    if not isinstance(payload, dict):
        return ""
    post_id = payload.get("post_id")
    story = payload.get("story")
    if not isinstance(post_id, str) or not post_id.strip():
        return ""
    if not isinstance(story, list) or not all(isinstance(item, dict) for item in story):
        return ""

    head_parts: list[str] = []
    if title is not None:
        head_parts.append(f"<title>{html.escape(title)}</title>")
    if canonical_clean:
        head_parts.append(f'<link rel="canonical" href="{html.escape(canonical_clean, quote=True)}">')
    if og_url_clean:
        head_parts.append(f'<meta property="og:url" content="{html.escape(og_url_clean, quote=True)}">')
    if og_image and og_image.strip():
        head_parts.append(f'<meta property="og:image" content="{html.escape(og_image.strip(), quote=True)}">')

    script_json = _safe_script_json(payload)
    return (
        f"<!doctype html><html><head>{''.join(head_parts)}</head>"
        f'<body><script type="application/json" data-sjs>{script_json}</script></body></html>'
    )


def decode_compact_grid_html(raw_html: str) -> str:
    """Convert a `facebook-compact-grid` envelope into synthetic HTML for `_parse_grid_candidates`."""
    data = _extract_compact_payload(raw_html)
    if data is None:
        return ""

    payload = data.get("payload")
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        return ""

    script_json = _safe_script_json(payload)
    return (
        "<!doctype html><html><head></head>"
        f'<body><script type="application/json" data-sjs>{script_json}</script></body></html>'
    )
