"""Name what a Pinterest photo shows with two models that do not see each other's answer.

The first two models of `chatgpt_chain` that answer look at the photo (normally ChatGPT on the STB box and agy); only
what both say is used. Asking the second model to confirm the first one's answer is not enough: for one photo it agreed with "Lotus 107B" and with "Jordan 195".
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

MIN_CONFIDENCE = 70
_FIELDS = ("person", "team", "vehicle", "season", "event")
_MODEL_CODE_RE = re.compile(r"[a-z]*\d+[a-z0-9]*")
_GENERIC_TEAM_WORDS = frozenset({"team", "scuderia", "racing", "f1", "formula", "one", "the", "grand", "prix", "motorsport"})

_PROMPT = """Identify what this {niche} photo shows. The answer becomes the caption of a history page, so a wrong name is worse than no answer.
{hint}
Work from evidence you can see: race number, livery, sponsor names, names written on the vehicle or clothes, helmet design, body shape, place. Then check that they fit together: was this person with this team, in this vehicle, with this number, in this season? Leave a field empty when two answers would fit.

Reply with ONLY one JSON object, no code and no other text:
{{"identified": true|false, "person": "full name of the main person or driver", "team": "", "vehicle": "make and model, for example Lotus 79", "season": "year", "event": "only when the photo proves it", "evidence": "what you saw", "confidence": 0-100}}
Set identified to false when neither the person nor the vehicle can be named."""


def last_json_object(raw: str, required_key: str) -> dict | None:
    """The last JSON object in `raw` that holds `required_key`; ChatGPT may put tool code in front of its answer."""
    decoder, found, index = json.JSONDecoder(strict=False), None, 0
    while (start := raw.find("{", index)) >= 0:
        try:
            value, index = decoder.raw_decode(raw, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(value, dict) and required_key in value:
            found = value
    return found


def _plain(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 ]+", " ", ascii_text.lower()).strip()


def _clean_answer(raw: str) -> dict:
    """The answer's text fields, or {} when the model could not name the photo."""
    answer = last_json_object(raw or "", "identified")
    if answer is None:
        raise ValueError("no identification in the reply")
    try:
        confidence = float(answer.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0
    if answer.get("identified") is not True or confidence < MIN_CONFIDENCE:
        return {}
    return {field: str(answer.get(field) or "").strip() for field in _FIELDS}


def _model_codes(vehicle: str) -> set[str]:
    """"McLaren MP4/4" -> {"mp44"}, "Ferrari 126 C2" -> {"126c2"}."""
    words = _plain(re.sub(r"(?<=\d)[/\- ](?=[a-z]?\d)|(?<=[a-z])[/\- ](?=\d)", "", vehicle.lower())).split()
    return {word for word in words if _MODEL_CODE_RE.fullmatch(word)}


def agreed_claim(first: dict, second: dict) -> dict | None:
    """The fields both answers support; None when they contradict each other or share no name."""
    surnames = [_plain(answer.get("person", "")).split()[-1:] for answer in (first, second)]
    teams = [set(_plain(answer.get("team", "")).split()) - _GENERIC_TEAM_WORDS for answer in (first, second)]
    if all(surnames) and surnames[0] != surnames[1]:
        return None
    if all(teams) and not teams[0] & teams[1]:
        return None
    person = first["person"] if all(surnames) else ""
    vehicle = first["vehicle"] if _model_codes(first.get("vehicle", "")) & _model_codes(second.get("vehicle", "")) else ""
    if not person and not vehicle:
        return None
    team = first["team"] if all(teams) else ""
    season = first["season"] if first.get("season") and _plain(first["season"]) == _plain(second.get("season", "")) else ""
    event = first["event"] if first.get("event") and _plain(first["event"]) == _plain(second.get("event", "")) else ""
    named = {"person": person, "vehicle": vehicle, "team": team, "season": season, "event": event}
    return {field: value for field, value in named.items() if value}


def claim_texts(claim: dict) -> tuple[str, str]:
    """(title, description) made only from the agreed fields.

    No model writes these: asked to word the claim, one added the car and year the two models had just disagreed about.
    """
    person, vehicle, team = claim.get("person"), claim.get("vehicle"), claim.get("team")
    title = ", ".join(value for value in (person, vehicle or team, claim.get("season")) if value)[:60]
    subject = " with ".join(value for value in (person, f"the {vehicle}" if vehicle else team) if value)
    if vehicle and team and team.lower() not in vehicle.lower():
        subject += f" of {team}"
    if claim.get("season"):
        subject += f" in the {claim['season']} season"
    if claim.get("event"):
        subject += f", {claim['event']}"
    return title, f"{subject[:1].upper()}{subject[1:]}."


def identify_twice(image_bytes: bytes, niche: str, pin_text: str = "", fanpage_id: int | None = None) -> dict | None:
    """The claim two models support, or None: an unsure photo is skipped, never guessed."""
    from app.services import ai_doubt
    from app.services.chatgpt_chain import answers
    from app.services.design_images import _vision_datauri

    hint = f'The pin came with this text, which is often wrong: "{pin_text.strip()[:400]}"' if pin_text.strip() else ""
    opinions = []
    for provider, answer in answers(
        _PROMPT.format(niche=niche or "sports", hint=hint), _clean_answer, context="pinterest_identify",
        image_url=_vision_datauri(image_bytes), fanpage_id=fanpage_id,
    ):
        if not answer:
            logger.info("Pinterest identification: %s could not name the photo", provider)
            return None
        opinions.append((provider, answer))
        if len(opinions) == 2:
            break
    if len(opinions) < 2:
        ai_doubt.note_failure()
        return None
    claim = agreed_claim(opinions[0][1], opinions[1][1])
    logger.info("Pinterest identification: %s | used=%s", opinions, claim)
    return claim
