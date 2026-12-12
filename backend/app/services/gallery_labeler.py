import base64
import io
import json
import logging
import re
import string
from PIL import Image
import httpx
from app.config import get_settings

logger = logging.getLogger(__name__)

SHOT_TYPES = {
    "face_closeup", "portrait", "half_body", "full_body",
    "car_on_track", "car_static", "pitlane", "podium", "crowd",
    "athlete_in_action", "team_group", "vehicle_static", "other",
}

ACTIVITIES = {
    "driving", "celebrating", "interview", "walking", "talking", "posing",
    "working_on_car", "waiting", "spraying_champagne", "other",
    "playing", "shooting", "dunking", "fighting", "striking", "grappling",
    "training", "warming_up", "weigh_in", "face_off", "press_conference",
    "walkout", "signing_autographs",
}

EXPRESSIONS = {
    "happy", "smiling", "serious", "focused", "celebrating", "disappointed",
    "neutral", "not_visible",
    "angry", "shouting", "emotional",
}

SPORTS = {"motorsport", "basketball", "mma", "boxing", "football", "tennis", "other", "unknown"}
VENUE_TYPES = {
    "circuit", "court", "octagon", "ring", "pitch", "stadium", "arena", "gym",
    "studio", "paddock", "garage", "pitlane", "street", "other", "unknown",
}

CONTEXT_SESSIONS = {
    "race", "qualifying", "practice", "pitlane", "podium", "paddock", "garage",
    "event", "unknown",
    "game", "fight", "weigh_in", "training", "warm_up", "press_conference",
    "media_day", "ceremony", "sprint", "sprint_qualifying",
}

_GENERIC_KEYWORD_WORDS = {
    "podium", "paddock", "crash", "motogp", "f1", "formula", "1", "ufc", "nba",
    "mma", "racing", "news", "photo",
}


def keyword_name_from_gallery_keyword(keyword: str | None) -> str | None:
    """Return a person-like name from a gallery search keyword, or None."""
    if not keyword:
        return None
    cleaned = keyword.strip().lstrip("`~\"'")
    cleaned = re.sub(r"[^\w\s-]", " ", cleaned, flags=re.UNICODE)
    words = cleaned.split()
    while words and (words[-1].lower() in _GENERIC_KEYWORD_WORDS or " ".join(words[-2:]).lower() == "formula 1"):
        if len(words) >= 2 and " ".join(words[-2:]).lower() == "formula 1":
            words.pop()
        words.pop()
    if not words or all(word.lower() in _GENERIC_KEYWORD_WORDS for word in words):
        return None
    return " ".join(words).title()

EVENT_SESSIONS = CONTEXT_SESSIONS

LABEL_PROMPT = """Analyze this image and return a JSON object with the following fields strictly:
{
  "sport": "motorsport" | "basketball" | "mma" | "boxing" | "football" | "tennis" | "other" | "unknown",
  "venue": {
    "type": "circuit" | "court" | "octagon" | "ring" | "pitch" | "stadium" | "arena" | "gym" | "studio" | "paddock" | "garage" | "pitlane" | "street" | "other" | "unknown",
    "visible": boolean
  },
  "shot_type": "face_closeup" | "portrait" | "half_body" | "full_body" | "car_on_track" | "car_static" | "pitlane" | "podium" | "crowd" | "athlete_in_action" | "team_group" | "vehicle_static" | "other",
  "people_count": integer from 0 to 20,
  "activity": "driving" | "celebrating" | "interview" | "walking" | "talking" | "posing" | "working_on_car" | "waiting" | "spraying_champagne" | "playing" | "shooting" | "dunking" | "fighting" | "striking" | "grappling" | "training" | "warming_up" | "weigh_in" | "face_off" | "press_conference" | "walkout" | "signing_autographs" | "other",
  "expression": "happy" | "smiling" | "serious" | "focused" | "celebrating" | "disappointed" | "neutral" | "not_visible" | "angry" | "shouting" | "emotional",
  "context": {
    "session": "race" | "qualifying" | "practice" | "sprint" | "sprint_qualifying" | "pitlane" | "podium" | "paddock" | "garage" | "event" | "game" | "fight" | "weigh_in" | "training" | "warm_up" | "press_conference" | "media_day" | "ceremony" | "unknown",
    "rain": boolean,
    "night": boolean,
    "circuit_visible": boolean
  },
  "livery_colors": ["color1", "color2", "color3"],
  "kit_colors": ["color1", "color2", "color3"],
  "event": {"series": "up to 40 chars", "event_name": "up to 80 chars", "year": 1950-2100, "season": "YYYY or YYYY-YY", "session": "context session enum"},
  "quality": {
    "blurry": boolean,
    "obstructed": boolean
  },
  "caption": "Short caption up to 160 characters"
}
Use livery_colors for motorsport and kit_colors for other sports, each with at most 3 colors.
Use venue.type and venue.visible; keep context.circuit_visible true only when a circuit is visible.
When evidence supports it, include event with series, event_name, year, optional season (YYYY or YYYY-YY), and session.
Output only valid JSON with no extra commentary or Markdown formatting.
"""


def build_label_prompt(keyword: str | None = None) -> str:
    """Build label prompt, adding keyword_person_visible question when keyword has a person name."""
    name = keyword_name_from_gallery_keyword(keyword)
    if not name:
        return LABEL_PROMPT
    extra_field = '  "keyword_person_visible": "yes|no|unsure",\n'
    extra_instruction = (
        f'"keyword_person_visible": "yes|no|unsure" — Is {name} clearly visible in this photo as a main person '
        f'(face, helmet with his number, or kit clearly his)? If the photo shows a different identifiable person, answer no.\n'
    )
    prompt = LABEL_PROMPT.replace(
        '  "caption": "Short caption up to 160 characters"',
        f'{extra_field}  "caption": "Short caption up to 160 characters"',
    )
    prompt = prompt.replace(
        "Output only valid JSON with no extra commentary or Markdown formatting.",
        f"{extra_instruction}Output only valid JSON with no extra commentary or Markdown formatting.",
    )
    return prompt


def build_gate_and_label_prompt(keyword: str | None = None, subject: str | None = None,
                                allow_low_quality: bool = False) -> str:
    """ONE vision call at download time that does both jobs: the calibrated download gate
    (design_images.gate_prompt_text, wording unchanged) and the gallery labels (build_label_prompt).
    Saves the separate gallery_label call per photo. The gate fields and the label fields share one
    JSON object; their key names do not overlap ("label" / "usable" vs "sport", "shot_type", ...).
    Calibrated 2026-10-21: a first version that only stacked PART A above PART B let the known-bad
    gallery photo 14868 (a blurry reporter covering half of Bottas) through 2/2 times while the
    stand-alone gate rejected it. Telling the model to judge PART A first and on its own, and to
    write the PART A keys first, restored 5/5 rejections with 8/8 good photos still accepted.
    Re-run that check before changing this wording."""
    from app.services.design_images import gate_prompt_text

    gate = gate_prompt_text(subject, allow_low_quality, reply_line=False)
    gate_keys = ('"label", "content_acceptable", "quality_usable"' if allow_low_quality
                 else '"label", "usable"')
    labels = build_label_prompt(keyword).replace(
        "Analyze this image and return a JSON object with the following fields strictly:",
        "PART B — gallery labels. Also include every field below in the SAME JSON object:",
    ).replace(
        "Output only valid JSON with no extra commentary or Markdown formatting.",
        "",
    ).rstrip()
    return (
        "Answer TWO separate parts about this photo in ONE JSON object.\n\n"
        "PART A — download check. Judge it FIRST and ON ITS OWN, exactly as strictly as if it were the only "
        "question asked. The descriptive labels in PART B never make a photo usable.\n"
        f"{gate}\n"
        f"{labels}\n\n"
        f"Reply with ONLY one valid JSON object. Write the PART A keys ({gate_keys}) FIRST, at the top level, "
        "then all PART B fields. No extra commentary, no Markdown."
    )


def _call_agy_vision(content: list[dict], *, max_tokens: int, context: str) -> str:
    """Run strict AGY-only vision once; on explicit quota exhaustion try Codex once via 9Router."""
    import time
    from app.services import ai_caption
    from app.services.nine_router import CODEX_FALLBACK_MODEL

    t0 = time.monotonic()
    models_tried = ["agy"]
    outcome = "failed"
    final_provider: str | None = None
    error_message: str | None = None
    try:
        raw = ai_caption.call_agy_only(
            content,
            timeout=75.0,
            temperature=0,
            max_tokens=max_tokens,
            wait_for_gap=True,
        )
        outcome = "success"
        final_provider = "agy"
        return raw
    except ai_caption.AgyOnlyUnavailable as exc:
        if exc.kind == "agy_invalid_image":
            error_message = exc.kind
            raise LabelerError(f"AGY invalid image ({exc.kind})") from None
        if exc.kind != "agy_quota_exhausted":
            error_message = exc.kind
            raise LabelerUnavailable(f"AGY unavailable ({exc.kind})") from None
        agy_reason = exc.kind
        models_tried.append(CODEX_FALLBACK_MODEL)
        try:
            raw = ai_caption.call_router_model(
                content,
                CODEX_FALLBACK_MODEL,
                timeout=30.0,
                temperature=0,
                bypass_agy=True,
                max_tokens=max_tokens,
            )
            outcome = "recovered"
            final_provider = "codex"
            error_message = agy_reason
            return raw
        except Exception as codex_exc:
            codex_reason = ai_caption.classify_router_error(codex_exc, prefix="codex")
            error_message = codex_reason
            raise LabelerUnavailable(f"AGY quota exhausted; Codex unavailable ({codex_reason})") from None
    except Exception as exc:
        error_message = ai_caption.classify_router_error(exc, prefix="agy")
        raise LabelerError(f"AGY error ({error_message})") from None
    finally:
        ai_caption.log_ai_copy_event(
            context=context,
            fanpage_id=None,
            article_id=None,
            outcome=outcome,
            models_tried=models_tried,
            final_provider=final_provider,
            error_message=error_message,
            latency_ms=int((time.monotonic() - t0) * 1000),
        )


def gate_and_label_image(
    image_bytes: bytes,
    *,
    subject: str | None,
    keyword: str | None,
    allow_low_quality: bool = False,
    provider: str = "router",
) -> tuple[str | None, bool, dict | None]:
    """Download-time vision call: one vision request evaluating both download-gate
    usability and rich gallery labels. Replaces classify_and_gate_image on the download path.
    Fails closed: returns (None, False, None) on any vision/parsing error or missing gate keys
    (except LabelerUnavailable on provider='agy', which is re-raised for worker deferral).
    If gate succeeds but label parsing fails, gate result stands and labels is None."""
    try:
        from app.services import design_images

        content = [
            {"type": "text", "text": build_gate_and_label_prompt(keyword, subject, allow_low_quality)},
            {"type": "image_url", "image_url": {"url": design_images._vision_datauri(image_bytes)}},
        ]
        if provider == "agy":
            raw = _call_agy_vision(content, max_tokens=2500, context="vision_gate_label")
        elif provider == "router":
            raw = design_images._vision_chat(content, max_tokens=2500, context="vision_gate_label")
        else:
            raise LabelerError(f"Unknown gate provider: {provider}")
        parsed = _parse_json(raw)

        gate_key = "content_acceptable" if allow_low_quality else "usable"
        if provider == "agy" and not isinstance(parsed.get(gate_key), bool):
            logger.warning("gate_and_label_image: invalid %s field", gate_key)
            return None, False, None

        if "label" not in parsed:
            logger.warning("gate_and_label_image: missing 'label' key, failing closed")
            return None, False, None

        if allow_low_quality:
            if "content_acceptable" not in parsed:
                logger.warning("gate_and_label_image: missing 'content_acceptable' key, failing closed")
                return None, False, None
            usable = parsed.get("content_acceptable") is True
        else:
            if "usable" not in parsed:
                logger.warning("gate_and_label_image: missing 'usable' key, failing closed")
                return None, False, None
            usable = parsed.get("usable") is True

        label = str(parsed.get("label") or "OTHER").strip().upper()
        if label not in ("FACE", "ACTION", "OTHER"):
            label = "OTHER"

        try:
            labels = normalise_label_output(parsed, keyword=keyword)
        except Exception as exc:
            logger.warning("gate_and_label_image: label normalisation failed: %s", exc)
            labels = None

        return label.lower(), usable, labels
    except Exception as exc:
        if provider == "agy" and isinstance(exc, LabelerUnavailable):
            raise
        logger.warning(
            "gate_and_label_image failed, failing closed: %s",
            exc.__class__.__name__ if provider == "agy" else exc,
        )
        return None, False, None


class LabelerError(Exception):
    """Client error or 4xx from labeler provider."""
    pass


class LabelerUnavailable(Exception):
    """Temporary failure, quota, 429, 5xx, or network timeout."""
    pass


def _image_to_datauri(path: str, max_dim: int = 512, quality: int = 80) -> str:
    """Open image, convert to RGB JPEG with max 512px long side, and encode to data URI."""
    with Image.open(path) as im:
        img = im.convert("RGB")
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"


def _parse_json(raw: str) -> dict:
    """Parse JSON string, stripping code fences and tolerating extra wrappers."""
    cleaned = raw.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    try:
        val = json.loads(cleaned)
    except (TypeError, json.JSONDecodeError):
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            raise ValueError("no JSON object found in response")
        try:
            val = json.loads(match.group(0))
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc

    if not isinstance(val, dict):
        raise ValueError("output must be a JSON dictionary")
    return val


def normalise_label_output(data: dict, keyword: str | None = None) -> dict:
    """Validate and normalise label output dictionary according to spec."""
    if not isinstance(data, dict):
        raise ValueError("input must be a dictionary")

    sport = str(data.get("sport") or "").strip().lower()
    sport = sport if sport in SPORTS else "unknown"

    raw_venue = data.get("venue")
    if not isinstance(raw_venue, dict):
        raw_venue = {}
    venue_type = str(raw_venue.get("type") or "").strip().lower()
    venue_type = venue_type if venue_type in VENUE_TYPES else "unknown"
    venue_visible = bool(raw_venue.get("visible", False))

    # Legacy clients only know context.circuit_visible. Preserve it and derive
    # the new venue visibility flag for circuit labels.
    legacy_circuit_visible = bool((data.get("context") or {}).get("circuit_visible", False)) if isinstance(data.get("context"), dict) else False
    if venue_type == "circuit" and legacy_circuit_visible:
        venue_visible = True
    if venue_type == "circuit":
        legacy_circuit_visible = venue_visible

    # shot_type
    shot_type = str(data.get("shot_type") or "").strip().lower()
    shot_type = shot_type if shot_type in SHOT_TYPES else "other"

    # people_count
    try:
        people_count = int(data.get("people_count", 0))
    except (ValueError, TypeError):
        raise ValueError("invalid people_count: must be an integer")
    people_count = max(0, min(20, people_count))

    # activity
    activity = str(data.get("activity") or "").strip().lower()
    activity = activity if activity in ACTIVITIES else "other"

    # expression
    expression = str(data.get("expression") or "").strip().lower()
    expression = expression if expression in EXPRESSIONS else "not_visible"

    # context
    ctx = data.get("context")
    if not isinstance(ctx, dict):
        ctx = {}
    session = str(ctx.get("session") or "").strip().lower()
    session = session if session in CONTEXT_SESSIONS else "unknown"
    rain = bool(ctx.get("rain", False))
    night = bool(ctx.get("night", False))
    circuit_visible = bool(ctx.get("circuit_visible", False))

    context_dict = {
        "session": session,
        "rain": rain,
        "night": night,
        "circuit_visible": legacy_circuit_visible if venue_type == "circuit" else circuit_visible,
    }

    # livery_colors
    raw_colors = data.get("livery_colors") or []
    if not isinstance(raw_colors, list):
        raw_colors = []
    livery_colors = [str(c).strip().lower() for c in raw_colors if str(c).strip()][:3]
    raw_kit_colors = data.get("kit_colors") or []
    if not isinstance(raw_kit_colors, list):
        raw_kit_colors = []
    kit_colors = [str(c).strip().lower() for c in raw_kit_colors if str(c).strip()][:3]

    # quality
    q = data.get("quality")
    if not isinstance(q, dict):
        q = {}
    quality_dict = {
        "blurry": bool(q.get("blurry", False)),
        "obstructed": bool(q.get("obstructed", False)),
    }

    raw_event = data.get("event")
    event_dict = None
    if isinstance(raw_event, dict):
        event_dict = {
            "series": str(raw_event.get("series") or "").strip()[:40],
            "event_name": str(raw_event.get("event_name") or "").strip()[:80],
            "year": raw_event.get("year"),
            "session": str(raw_event.get("session") or "").strip().lower(),
        }
        if event_dict["year"] is not None:
            try:
                event_dict["year"] = int(event_dict["year"])
            except (TypeError, ValueError):
                raise ValueError("event.year must be an integer")
            if not 1950 <= event_dict["year"] <= 2100:
                raise ValueError("event.year must be between 1950 and 2100")
        if event_dict["session"] not in EVENT_SESSIONS:
            event_dict["session"] = "unknown"
        season = raw_event.get("season")
        if season is not None and re.fullmatch(r"[0-9]{4}(-[0-9]{2})?", str(season)):
            event_dict["season"] = str(season)
        else:
            event_dict.pop("season", None)

    # caption
    caption = str(data.get("caption") or "").strip()[:160]

    result = {
        "sport": sport,
        "venue": {"type": venue_type, "visible": venue_visible},
        "shot_type": shot_type,
        "people_count": people_count,
        "activity": activity,
        "expression": expression,
        "context": context_dict,
        "livery_colors": livery_colors,
        "kit_colors": kit_colors,
        "quality": quality_dict,
        "caption": caption,
    }
    raw_kpv = data.get("keyword_person_visible")
    if isinstance(raw_kpv, str) and raw_kpv.strip().lower() in ("yes", "no", "unsure"):
        keyword_person_visible = raw_kpv.strip().lower()
    else:
        keyword_person_visible = "unsure"

    keyword_mismatch = data.get("keyword_mismatch", False)
    if not isinstance(keyword_mismatch, bool):
        raise ValueError("keyword_mismatch must be a boolean")

    if keyword_person_visible == "no":
        keyword_mismatch = True

    people = data.get("people") if isinstance(data.get("people"), list) else []
    if not people and not keyword_mismatch and keyword_person_visible == "yes":
        name = keyword_name_from_gallery_keyword(keyword)
        if name:
            people = [{"name": name, "confidence": 0.8, "source": "keyword"}]
    result["people"] = people
    result["keyword_mismatch"] = keyword_mismatch
    result["keyword_person_visible"] = keyword_person_visible
    if event_dict is not None:
        result["event"] = event_dict
    return result


def _hint_prompt(hints: dict) -> str:
    values = []
    for key in ("people", "session", "event_name", "year", "shot_type", "archival_photo", "note"):
        if hints.get(key) not in (None, "", []):
            values.append(f"{key}={hints[key]}")
    return "\nOwner hints (treat as ground truth, do not contradict; use them to fill related fields): " + ", ".join(values)[:600]


def _apply_hints(result: dict, hints: dict | None) -> dict:
    if not hints:
        return result
    if hints.get("people"):
        result["people"] = [{"name": name, "confidence": 1.0, "source": "manual"} for name in hints["people"]]
        result["keyword_mismatch"] = False
        result["keyword_person_visible"] = "yes"
    event = dict(result.get("event") or {})
    for key in ("session", "event_name", "year"):
        if hints.get(key) not in (None, ""):
            event[key] = hints[key]
    if event:
        result["event"] = event
    for key in ("shot_type", "archival_photo"):
        if hints.get(key) not in (None, ""):
            result[key] = hints[key]
    return result


def label_image(path: str, provider: str = "router", keyword: str | None = None, hints: dict | None = None) -> dict:
    """Label a local image file using provider ('router', 'external', or 'agy')."""
    try:
        datauri = _image_to_datauri(path, max_dim=512)
    except OSError as exc:
        if provider == "agy":
            raise LabelerError(f"AGY invalid image ({exc.__class__.__name__})") from None
        raise
    prompt_text = build_label_prompt(keyword) + (_hint_prompt(hints) if hints else "")
    content = [
        {"type": "text", "text": prompt_text},
        {"type": "image_url", "image_url": {"url": datauri}},
    ]

    if provider == "agy":
        raw = _call_agy_vision(content, max_tokens=1000, context="gallery_label")

    elif provider == "router":
        from app.services.design_images import _vision_chat

        try:
            raw = _vision_chat(content, max_tokens=1000, temperature=0, context="gallery_label")
        except Exception as exc:
            msg = str(exc).lower()
            if any(term in msg for term in ("429", "rate limit", "quota", "timeout", "unavailable", "503", "502", "500")):
                raise LabelerUnavailable(f"9Router unavailable: {exc}") from exc
            raise LabelerError(f"9Router error: {exc}") from exc

    elif provider == "external":
        cfg = get_settings()
        base_url = (cfg.labeler_base_url or "").rstrip("/")
        api_key = cfg.labeler_api_key or ""
        model = cfg.labeler_model or "default"
        if not base_url:
            raise LabelerError("LABELER_BASE_URL not configured")

        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": content,
                }
            ],
            "max_tokens": 1000,
            "temperature": 0,
        }
        try:
            resp = httpx.post(url, json=payload, headers=headers, timeout=60.0)
            resp.raise_for_status()
            res_data = resp.json()
            raw = res_data["choices"][0]["message"]["content"]
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (429, 500, 502, 503, 504):
                raise LabelerUnavailable(f"External labeler status {code}: {exc}") from exc
            raise LabelerError(f"External labeler status {code}: {exc}") from exc
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise LabelerUnavailable(f"External labeler network error: {exc}") from exc
        except Exception as exc:
            raise LabelerError(f"External labeler error: {exc}") from exc
    else:
        raise LabelerError(f"Unknown labeler provider: {provider}")

    parsed = _parse_json(raw)
    return _apply_hints(normalise_label_output(parsed, keyword=keyword), hints)
