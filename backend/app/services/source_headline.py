"""The source's own headline for IG and Facebook recreate cards.

Owner 2026-12-18: a recreated card keeps the headline of the post it recreates. The words are never
rewritten. The model may only mark the two highlight parts with ``**``, and translates faithfully when
the source is in another language than the page. Any change to the words falls back to the source text.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata

from app.services.fanpage_language import fanpage_language, language_name

logger = logging.getLogger(__name__)

_ATTEMPTS = 2
# Share of the source words a same-language answer keeps. A faithful translation keeps names and numbers
# only; a reworded headline in the same language keeps most of its words.
SAME_LANGUAGE_OVERLAP = 0.5
_WORD_RE = re.compile(r"[\w]+", re.UNICODE)
_QUOTES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"'})


def plain(text: str | None) -> str:
    """The headline as one line, without highlight marks."""
    return " ".join((text or "").replace("**", "").translate(_QUOTES).split())


def _words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKC", plain(text)).casefold()
    return _WORD_RE.findall(folded)


def same_words(candidate: str, source: str) -> bool:
    """True when the candidate has exactly the source words in the same order (case and marks ignored)."""
    return bool(_words(source)) and _words(candidate) == _words(source)


def _overlap(candidate: str, source: str) -> float:
    src = set(_words(source))
    return len(src & set(_words(candidate))) / max(1, len(src))


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,:]\d+)*", plain(text)))


def _marks_ok(title: str) -> bool:
    return title.count("**") % 2 == 0


def _prompt(source: str, fanpage) -> str:
    lang = language_name(fanpage_language(fanpage))
    return (
        f'This is the headline of a post that the Facebook page "{fanpage.name}" recreates.\n'
        f"HEADLINE: {json.dumps(source, ensure_ascii=False)}\n"
        f"- The page writes in {lang}.\n"
        f"- If the headline is already in {lang}, keep every word exactly as it is, in the same order. "
        f"Do not reword, shorten, extend or correct it.\n"
        f"- Otherwise translate it faithfully into {lang}: the same facts, names and numbers, nothing added "
        f"or left out. Use the correct native spelling with every accent and special letter.\n"
        f"- Mark TWO parts with double asterisks, which render in the page's accent colour: (1) the main "
        f"person or team, and (2) the key fact (2 to 5 words). Never mark the whole headline or a lone small word.\n"
        f'Reply with JSON only: {{"source_language": "<ISO 639-1 code of the HEADLINE>", "headline": "<the headline>"}}'
    )


def _parse(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1]
    data = json.loads(text[text.find("{"): text.rfind("}") + 1])
    return str(data.get("source_language") or "").strip().lower()[:2], " ".join(str(data.get("headline") or "").split())


def source_headline(text: str, fanpage) -> str:
    """The source headline in the page's language with two highlight marks; the source text when unsure.

    Raises when the AI call itself fails (callers treat it as transient, like the old rewrite).
    """
    from app.services.ai_caption import generate_caption

    source = plain(text)
    if not source:
        return source
    page_lang = fanpage_language(fanpage).split("-")[0].lower()
    prompt = _prompt(source, fanpage)
    for _ in range(_ATTEMPTS):
        raw, _provider = generate_caption(prompt)
        try:
            src_lang, title = _parse(raw)
        except (ValueError, json.JSONDecodeError):
            logger.info("source headline: unreadable answer, asking again")
            continue
        if not title or not _marks_ok(title):
            continue
        if same_words(title, source):
            return title
        translated = (
            src_lang and src_lang != page_lang
            and _overlap(title, source) < SAME_LANGUAGE_OVERLAP
            and _numbers(source) <= _numbers(title)
        )
        if translated:
            return title
        logger.info("source headline: the model changed the words, asking again")
    logger.warning("source headline: keeping the source wording without highlights")
    return source
