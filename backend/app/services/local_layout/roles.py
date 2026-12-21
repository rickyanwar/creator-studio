"""Resolve who is the main subject and who goes in the inset from text and source image."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from app.services import design_images, vision_cache
from app.services.visual_sourcing import _names_are_same_person, get_name_variants

logger = logging.getLogger(__name__)

CONF_MIN = 0.6
# A main person the text never names is only taken from the source picture when the vision answer is this sure.
PAIR_CONF_MIN = 0.8
QUOTE_PAIR_CONF_MIN = 0.9
EQUAL_SPLIT_CONF_MIN = 0.4
QUOTE_PAIR_REASON = "quote signed by somebody else than the person in the picture"
# Who is who in the source picture decides the whole card: strongest vision models first, then the usual chain.
# They reason before answering, hence the budget.
ROLE_MODELS = design_images.STRONG_VISION_MODELS
ROLE_MAX_TOKENS = 4000
_FIRST_NAME_MIN_LEN = 3
Mode = Literal["news", "ig_recreate", "facebook_recreate"]

_PROMPT_PATH = Path(__file__).resolve().parents[2] / "assets" / "prompts" / "image_roles.txt"
_MAX_POST_TEXT_CHARS = 3000
_SIGNIFICANT_SURNAME_MIN_LEN = 4
_CACHE_KIND = "image_roles"
_VALID_MODES = frozenset({"news", "ig_recreate", "facebook_recreate"})
_VALID_ROLES = frozenset({"main", "inset", "second", "background"})
_VALID_SOURCES = frozenset({"printed_text", "caption", "number_or_livery", "face", "none"})
_VALID_VEHICLE_KINDS = frozenset({"motorcycle", "car", "none"})
_VALID_VEHICLE_ROLES = frozenset({"main", "second", "background"})
_VALID_STYLES = frozenset({"single", "inset", "split", "photo"})
_CLOSING_TAG_RE = re.compile(r"</\s*post_text\s*>", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{sport\}|\{names\}|\{text\}")


@dataclass(frozen=True)
class TextRoles:
    main: str | None                 # main subject according to the text
    second: str | None = None        # second PERSON according to the text
    people: tuple[str, ...] = ()     # all people named in the text
    text: str = ""                   # headline + story, or on-image text + caption
    speaker: str = ""                # who signed the quote; set only for a quote card


@dataclass(frozen=True)
class SeenPerson:
    name: str
    name_source: str
    role: str
    face_visible: bool
    area: float


@dataclass(frozen=True)
class SeenImage:
    people: tuple[SeenPerson, ...]
    vehicle_present: bool
    vehicle_kind: str
    race_number: str
    vehicle_role: str
    style: str
    confidence: float
    team: str = ""                   # team read from the livery of the vehicle


@dataclass(frozen=True)
class RoleDecision:
    confident: bool
    main: str | None
    second: str | None               # second person for the inset; None = no second person
    vehicle_only: bool               # the source shows only a vehicle as its subject
    vehicle_kind: str                # "motorcycle" | "car" | "none", from the image
    reason: str                      # short, for logs and the job note


def _normalize(value: str) -> str:
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", value or "") if not unicodedata.combining(ch)
    ).casefold()
    return " ".join(folded.replace(".", " ").replace("-", " ").replace("\u2019", "'").split())


def _match_word_tuples(va: tuple[str, ...], vb: tuple[str, ...]) -> bool:
    if not va or not vb:
        return False
    if va == vb:
        return True
    if len(va) >= 2 and len(vb) >= 2:
        sa, sb, fa, fb = va[-1], vb[-1], va[0], vb[0]
        if len(sa) < 3 or sa != sb:
            return False
        if fa == fb:
            return not (len(va) > 2 and len(vb) > 2 and va[1:-1] != vb[1:-1])
        # Allow a single-letter initial ("M. Marquez"), never two differing full first names.
        if (len(fa) == 1 or len(fb) == 1) and fa[0] == fb[0]:
            return True
        return (len(va) == 2 and len(vb) > 2 and fa in vb[1:-1]) or (len(vb) == 2 and len(va) > 2 and fb in va[1:-1])
    return _names_are_same_person(" ".join(va), " ".join(vb))


def _same_person(a: str, b: str) -> bool:
    va_base, vb_base = tuple(_normalize(a).split()), tuple(_normalize(b).split())
    if not va_base or not vb_base:
        return False
    if va_base == vb_base:
        return True
    a_vars = {tuple(_normalize(v).split()) for v in get_name_variants(" ".join(va_base))}
    b_vars = {tuple(_normalize(v).split()) for v in get_name_variants(" ".join(vb_base))}
    return any(_match_word_tuples(va, vb) for va in a_vars for vb in b_vars)


def _text_named_people(text: TextRoles) -> tuple[str, ...]:
    return tuple(c.strip() for c in (text.main, text.second, *text.people) if c and c.strip())


def _is_supported(person: SeenPerson, text: TextRoles) -> bool:
    name = person.name.strip()
    if not name:
        return False
    named_in_text = _text_named_people(text)
    if person.name_source == "printed_text" or any(_same_person(name, ref) for ref in named_in_text):
        return True
    words = _normalize(name).split()
    if not words or not text.text or len(words[-1]) < _SIGNIFICANT_SURNAME_MIN_LEN:
        return False
    surname, norm_text = words[-1], _normalize(text.text)
    if not re.search(rf"\b{re.escape(surname)}\b", norm_text):
        return False
    conflicting = any(
        len(ow := _normalize(other).split()) >= 2 and ow[-1] == surname and not _same_person(name, other)
        for other in named_in_text
    )
    if len(words) >= 2 and conflicting:
        first = words[0]
        if len(first) >= 2 and re.search(rf"\b{re.escape(first)}\b", norm_text):
            return True
        return bool(re.search(rf"\b{re.escape(first[0])}\s+{re.escape(surname)}\b", norm_text))
    return True


def _build_prompt(text: TextRoles, sport: str) -> str:
    def _clean(val: str) -> str:
        while _CLOSING_TAG_RE.search(val):
            val = _CLOSING_TAG_RE.sub("", val)
        return val

    unique_names: list[str] = []
    seen_norm: set[str] = set()
    for raw in _text_named_people(text):
        item = _clean(raw)
        key = _normalize(item)
        if item and key not in seen_norm:
            seen_norm.add(key)
            unique_names.append(item)
    safe_sport = _clean((sport or "").strip()) or "sports"
    safe_text = _clean(text.text or "")[:_MAX_POST_TEXT_CHARS]
    # Single-pass replacement avoids str.format() on JSON braces and keeps caption tokens inert.
    parts = {"{sport}": safe_sport, "{names}": ", ".join(unique_names) or "(none)", "{text}": safe_text}
    return _PLACEHOLDER_RE.sub(lambda match: parts[match.group(0)], _PROMPT_PATH.read_text(encoding="utf-8"))


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0].strip()
    if not text:
        raise ValueError("empty vision response")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("vision response is not a JSON object")
    return data


def _norm_choice(raw: Any, valid: frozenset[str], default: str) -> str:
    value = str(raw or "").strip().lower()
    return value if value in valid else default


def _parse_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError(f"invalid boolean for {field_name}: {value!r}")


def _parse_unit_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid number for {field_name}: {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"non-finite number for {field_name}: {value!r}")
    return max(0.0, min(1.0, num))


def _parse_person(raw: Any) -> SeenPerson:
    if not isinstance(raw, dict):
        raise ValueError("person entry must be a JSON object")
    raw_name, raw_area = raw.get("name"), raw.get("area")
    if raw_name is not None and not isinstance(raw_name, str):
        raise ValueError(f"invalid person name: {raw_name!r}")
    return SeenPerson(
        name=(raw_name or "").strip(),
        name_source=_norm_choice(raw.get("name_source"), _VALID_SOURCES, "none"),
        role=_norm_choice(raw.get("role"), _VALID_ROLES, "background"),
        face_visible=_parse_bool(raw.get("face_visible", False), "face_visible"),
        area=0.0 if raw_area is None else _parse_unit_float(raw_area, "area"),
    )


def _enforce_single_main(people: list[SeenPerson]) -> tuple[SeenPerson, ...]:
    main_indices = [idx for idx, p in enumerate(people) if p.role == "main"]
    if len(main_indices) <= 1:
        return tuple(people)
    winner = max(main_indices, key=lambda idx: people[idx].area)
    return tuple(
        SeenPerson(p.name, p.name_source, "second", p.face_visible, p.area)
        if p.role == "main" and idx != winner else p
        for idx, p in enumerate(people)
    )


def _parse_seen_image(data: dict[str, Any]) -> SeenImage:
    raw_people = data.get("people")
    if not isinstance(raw_people, list) or "confidence" not in data:
        raise ValueError("missing or invalid 'people'/'confidence'")
    confidence = _parse_unit_float(data["confidence"], "confidence")
    people = _enforce_single_main([_parse_person(item) for item in raw_people])
    raw_vehicle = data.get("vehicle")
    if raw_vehicle is None:
        v_present, v_kind, v_number, v_role, v_team = False, "none", "", "background", ""
    elif isinstance(raw_vehicle, dict):
        raw_num = raw_vehicle.get("race_number")
        v_present = _parse_bool(raw_vehicle.get("present", False), "vehicle.present")
        v_kind = _norm_choice(raw_vehicle.get("kind"), _VALID_VEHICLE_KINDS, "none")
        v_number = "" if raw_num is None else str(raw_num).strip()
        v_role = _norm_choice(raw_vehicle.get("role"), _VALID_VEHICLE_ROLES, "background")
        v_team = team.strip() if isinstance(team := raw_vehicle.get("team"), str) else ""
    else:
        raise ValueError("vehicle must be a JSON object")
    return SeenImage(
        people=people, vehicle_present=v_present, vehicle_kind=v_kind, race_number=v_number,
        vehicle_role=v_role, style=_norm_choice(data.get("style"), _VALID_STYLES, "photo"), confidence=confidence, team=v_team,
    )


def _seen_to_dict(seen: SeenImage) -> dict[str, Any]:
    return {
        "people": [asdict(p) for p in seen.people],
        "vehicle": {"present": seen.vehicle_present, "kind": seen.vehicle_kind, "race_number": seen.race_number, "role": seen.vehicle_role, "team": seen.team},
        "style": seen.style, "confidence": seen.confidence,
    }


def read_source_image(image: bytes, text: TextRoles, sport: str) -> SeenImage:
    """Ask vision to identify people and vehicles in the source image."""
    digest = vision_cache.image_digest(image)
    key = hashlib.sha256(json.dumps(
        {"sport": (sport or "").strip().lower(), "main": text.main or "", "second": text.second or "", "people": list(text.people), "text": text.text or "", "model": ROLE_MODELS[0]},
        sort_keys=True,
    ).encode("utf-8")).hexdigest()
    try:
        cached = vision_cache.get_cached(_CACHE_KIND, digest, key)
        if cached is not None:
            return _parse_seen_image(cached)
    except Exception as exc:
        logger.warning("read_source_image cache lookup failed: %s", exc)
    content = [{"type": "text", "text": _build_prompt(text, sport)}, {"type": "image_url", "image_url": {"url": design_images._vision_datauri(image, max_dim=1024)}}]
    raw = design_images._vision_chat(
        content, max_tokens=ROLE_MAX_TOKENS, temperature=0, context="local_layout_roles", preferred_models=ROLE_MODELS,
    )
    seen = _parse_seen_image(_parse_json_object(raw))
    try:
        vision_cache.put_cached(_CACHE_KIND, digest, key, _seen_to_dict(seen))
    except Exception as exc:
        logger.warning("read_source_image cache write failed: %s", exc)
    return seen


def _rejected(vehicle_kind: str, reason: str, *, vehicle_only: bool = False) -> RoleDecision:
    return RoleDecision(False, None, None, vehicle_only, vehicle_kind, reason)


def _pick_seen_main(seen: SeenImage) -> SeenPerson | None:
    mains = [p for p in seen.people if p.role == "main"]
    return max(mains, key=lambda p: p.area) if mains else None


def _pick_news_second(text: TextRoles, seen: SeenImage | None, main: str) -> str | None:
    text_second = (text.second or "").strip()
    if text_second and not _same_person(text_second, main):
        return text_second
    if seen is None:
        return None
    for role in ("inset", "second", "main"):
        for person in sorted((p for p in seen.people if p.role == role), key=lambda p: p.area, reverse=True):
            name = person.name.strip()
            if name and _is_supported(person, text) and not _same_person(name, main):
                return name
    return None


def _decide_news(text: TextRoles, seen: SeenImage | None, vehicle_kind: str) -> RoleDecision:
    text_main = (text.main or "").strip()
    if not text_main:
        return _rejected(vehicle_kind, "no main person in text")
    if seen is None:
        return RoleDecision(True, text_main, _pick_news_second(text, None, text_main), False, "none", "decided from text alone (no image)")
    seen_main = _pick_seen_main(seen)
    if seen.confidence >= CONF_MIN and seen_main and seen_main.name.strip():
        main_visible = any(p.name.strip() and _same_person(p.name, text_main) for p in seen.people)
        seen_in_text = bool(
            (text.second and text.second.strip() and _same_person(seen_main.name, text.second))
            or any(p.strip() and _same_person(seen_main.name, p) for p in text.people)
        )
        if not main_visible and not seen_in_text:
            return _rejected(vehicle_kind, f"image shows {seen_main.name.strip()}, not {text_main}")
    return RoleDecision(True, text_main, _pick_news_second(text, seen, text_main), False, vehicle_kind, "text confirmed by image")


def _pick_recreate_second(seen: SeenImage, text: TextRoles, chosen_main: str) -> str | None:
    insets = [p for p in seen.people if p.role == "inset"]
    seconds = [p for p in seen.people if p.role == "second"]
    secondary_count = len(insets) + len(seconds)
    if secondary_count == 0:
        return None
    cand = max(insets, key=lambda p: p.area) if insets else max(seconds, key=lambda p: p.area)
    cand_name = cand.name.strip()
    if cand_name:
        if _same_person(cand_name, chosen_main):
            return None
        return cand_name if (_is_supported(cand, text) or _first_name_supported(cand, text, seen)) else None
    if secondary_count != 1:
        return None
    for fallback in ((text.second or "").strip(), (text.main or "").strip()):
        if fallback and not _same_person(fallback, chosen_main):
            return fallback
    return None


def _first_name_supported(person: SeenPerson, text: TextRoles, seen: SeenImage) -> bool:
    """A quote that says only "Kimi" supports the Kimi Antonelli the picture clearly shows (job gpfans 1809640074499854).

    Only for a person vision recognised itself (face or caption) in a picture it is sure of, and only when no other
    named person in the text shares that first name.
    """
    words = _normalize(person.name).split()
    if len(words) < 2 or person.name_source not in ("face", "caption") or seen.confidence < PAIR_CONF_MIN:
        return False
    first = words[0]
    if len(first) < _FIRST_NAME_MIN_LEN or not text.text or not re.search(rf"\b{re.escape(first)}\b", _normalize(text.text)):
        return False
    return not any(
        len(ow := _normalize(other).split()) >= 2 and ow[0] == first and not _same_person(person.name, other)
        for other in _text_named_people(text)
    )


def _is_topic_with_person(subject: str, seen_name: str, people: tuple[str, ...]) -> bool:
    """True when the text's subject is a team or topic ("Williams") and the seen person is one the story names."""
    return any(_same_person(seen_name, p) for p in people) and not any(_same_person(subject, p) for p in people)


def _source_pairs_subject(seen: SeenImage, text: TextRoles, seen_main: SeenPerson) -> str | None:
    """The named partner when the source picture pairs a recognised main person with someone the text names.

    A quote card shows the person the quote is about, with the speaker in the circle, while the quote only
    says "he" (owner 2026-12-18, Clarkson on Hamilton). The picture is the evidence for the main person, so
    it has to be a clear face the vision step is sure of; the photos used later still pass the identity checks.
    """
    if seen.confidence < PAIR_CONF_MIN or seen_main.name_source != "face" or not seen_main.face_visible:
        return None
    partners = [
        p for p in seen.people
        if p.role in ("inset", "second") and p.name.strip()
        and _is_supported(p, text) and not _same_person(p.name, seen_main.name)
    ]
    return max(partners, key=lambda p: p.area).name.strip() if partners else None


def _quote_signed_by_other(seen: SeenImage, text: TextRoles, seen_main: SeenPerson) -> str | None:
    """Return the quote speaker when a clear single-person photo shows someone the quote never names.

    A quote signed by one person over a photo of another keeps the pictured person main and puts the speaker
    in the circle (owner 2026-12-21, job 28487).
    """
    speaker = (text.speaker or "").strip()
    if len(speaker.split()) < 2 or seen.confidence < QUOTE_PAIR_CONF_MIN:
        return None
    if seen_main.name_source != "face" or not seen_main.face_visible or len(seen_main.name.strip().split()) < 2:
        return None
    if sum(1 for p in seen.people if p.role != "background") != 1 or _same_person(speaker, seen_main.name):
        return None
    return speaker


def _equal_split_pair(seen: SeenImage, text: TextRoles) -> tuple[str, str] | None:
    """(main, second) of a side by side picture whose two people are both named in the text.

    Two halves of the same size leave vision unsure who is the main person, not who they are (owner 2026-12-19: the card
    of a story about two people dropped one of them). The text then decides; the photos still pass the identity checks.
    """
    people = [p for p in seen.people if p.role != "background"]
    if seen.style != "split" or seen.confidence < EQUAL_SPLIT_CONF_MIN or len(people) != 2:
        return None
    if not all(p.name.strip() and p.face_visible and _is_supported(p, text) for p in people):
        return None
    first, second = (p.name.strip() for p in people)
    if _same_person(first, second):
        return None
    text_main = (text.main or "").strip()
    if text_main and _same_person(second, text_main):
        return second, first
    return (first, second) if text_main and _same_person(first, text_main) else None


def _decide_recreate(text: TextRoles, seen: SeenImage | None, vehicle_kind: str) -> RoleDecision:
    if seen is None or seen.confidence < CONF_MIN:
        if seen is not None and (pair := _equal_split_pair(seen, text)):
            return RoleDecision(True, *pair, False, vehicle_kind, "side by side picture, main person from the text")
        return _rejected(vehicle_kind, "low or missing image confidence")
    non_bg = [p for p in seen.people if p.role != "background"]
    if not non_bg:
        if seen.vehicle_present and seen.vehicle_role == "main":
            owner = (text.main or "").strip() or None
            if owner is None:
                return _rejected(vehicle_kind, "vehicle-only image without main in text", vehicle_only=True)
            return RoleDecision(True, owner, None, True, vehicle_kind, "vehicle-only subject")
        return _rejected(vehicle_kind, "no main subject in image")
    seen_main = _pick_seen_main(seen)
    if seen_main is None:
        return _rejected(vehicle_kind, "no main person in image")
    text_main = (text.main or "").strip()
    if seen_main.name.strip():
        if not _is_supported(seen_main, text):
            partner = _source_pairs_subject(seen, text, seen_main)
            if partner is None and text_main and _first_name_supported(seen_main, text, seen):
                partner = text_main  # "typical Christian" signed Johnny Herbert, over a photo of Christian Horner
            if partner is None:
                if (quote_speaker := _quote_signed_by_other(seen, text, seen_main)) is not None:
                    return RoleDecision(True, seen_main.name.strip(), quote_speaker, False, vehicle_kind, QUOTE_PAIR_REASON)
                return _rejected(vehicle_kind, "seen main not supported by text")
            return RoleDecision(True, seen_main.name.strip(), partner, False, vehicle_kind, "source pairs the named speaker with the main person")
        agrees = (
            not text_main or _same_person(text_main, seen_main.name)
            or any(p.role in ("inset", "second") and p.name.strip() and _same_person(p.name, text_main) for p in seen.people)
            or bool(text.second and text.second.strip() and _same_person(seen_main.name, text.second))
            or _is_topic_with_person(text_main, seen_main.name, text.people)
        )
        if not agrees:
            return _rejected(vehicle_kind, "image and text disagree")
        chosen_main = seen_main.name.strip()
    else:
        if len(non_bg) != 1 or not text_main:
            return _rejected(vehicle_kind, "unnamed main person is ambiguous")
        chosen_main = text_main
    chosen_second = _pick_recreate_second(seen, text, chosen_main)
    if chosen_second and _same_person(chosen_second, chosen_main):
        chosen_second = None
    return RoleDecision(True, chosen_main, chosen_second, False, vehicle_kind, "image confirmed by text")


def decide(mode: Mode, text: TextRoles, seen: SeenImage | None) -> RoleDecision:
    """Decide main and inset people from text and image analysis without I/O."""
    if mode not in _VALID_MODES:
        raise ValueError(f"unknown mode: {mode!r}")
    vehicle_kind = seen.vehicle_kind if (seen and seen.vehicle_present and seen.vehicle_kind in ("motorcycle", "car")) else "none"
    return _decide_news(text, seen, vehicle_kind) if mode == "news" else _decide_recreate(text, seen, vehicle_kind)


def resolve_roles(*, mode: Mode, text: TextRoles, source_image: bytes | None, sport: str) -> RoleDecision:
    """Read the source image (fail-safe on vision errors) and resolve subject roles."""
    if mode not in _VALID_MODES:
        raise ValueError(f"unknown mode: {mode!r}")
    seen: SeenImage | None = None
    if source_image:
        try:
            seen = read_source_image(source_image, text, sport)
        except Exception as exc:
            logger.warning("resolve_roles vision failed (%s): %s", mode, exc)
            seen = None
    return decide(mode, text, seen)
