"""Long post text (for search) for Pinterest photos, for brands that switch it on.

Facts come from Wikipedia and the checked caption, never from the model's memory. Sentences with a number or year that
is in neither are removed, and without enough text left the post keeps its short caption.
"""
from __future__ import annotations

import logging
import re

import httpx

logger = logging.getLogger(__name__)

_WIKI_API = "https://en.wikipedia.org/w/api.php"
_WIKI_HEADERS = {"User-Agent": "photo-caption-research/1.0"}
_WIKI_PAGES = 3
_NOTES_PER_PAGE = 7000
_MIN_WORDS = 80
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“‘'])")
_HASHTAG_TAIL_RE = re.compile(r"(?:\s*#\w+)+\s*$")
_PHOTO_TALK_RE = re.compile(r"\bpictured\b|\bseen here\b|\bin this (?:photo|picture|image|shot)\b|\bthis (?:photo|picture|image|shot) (?:shows|captures)\b", re.IGNORECASE)

_PROMPT = """Write the text of a Facebook post for a history page about {niche}. The post shows one archive photo. Readers scroll fast and people also find it through search, so tell one short story well.

PHOTO: {title}
CHECKED CAPTION: {description}

NOTES (the only source of facts; pages about something else must be ignored):
{notes}

HOW TO WRITE
- Language: {language}. Length: 120 to 170 words, in 2 or 3 short paragraphs with an empty line between them.
- Open with the story, not with the photo. The first sentence is at most 125 characters and gives a striking fact about the person, team or car, using the full name people search for.
- Never describe the photo itself. Do not use the words "pictured", "seen here", "in this photo", "this image", "this shot" or "captured", and do not start with "<name> with <team>".
- Then keep only the one or two most interesting things from the NOTES: what made them special, a key result, a rival, how they are remembered. Leave everything else out.
- Use the full names of the driver, team, car, season or circuit where they fit naturally. Do not repeat them just to repeat them.
- Plain, lively sentences, like a knowledgeable fan telling a friend.

FACTS
- Every name, number, date, result and quote must be in the NOTES or the CHECKED CAPTION. Leave out what is not there.
- The CHECKED CAPTION is all that is known about the photo itself. When it names no car, season or race, do not say or hint which one the photo shows; write about the person and the team instead.
- Do not say at which race, place or moment the photo was taken unless the CHECKED CAPTION says so.
- No invented quotes, feelings or thoughts of real people.
- Do not copy sentences from the NOTES; write them new.
- No headings, lists, hashtags, emojis, links, or words about the notes or sources.

Reply with ONLY one JSON object: {{"article": "the full text, paragraphs separated by \\n\\n"}}"""


def wikipedia_notes(query: str) -> str:
    """Plain text of the best matching English Wikipedia pages ("" when nothing was found)."""
    try:
        with httpx.Client(headers=_WIKI_HEADERS, timeout=15.0) as client:
            found = client.get(_WIKI_API, params={
                "action": "query", "list": "search", "srsearch": query[:200], "srlimit": _WIKI_PAGES, "format": "json",
            })
            found.raise_for_status()
            notes = []
            for hit in found.json()["query"]["search"]:
                page = client.get(_WIKI_API, params={
                    "action": "query", "prop": "extracts", "explaintext": 1, "pageids": hit["pageid"], "format": "json",
                })
                page.raise_for_status()
                text = page.json()["query"]["pages"][str(hit["pageid"])].get("extract") or ""
                notes.append(f"## {hit['title']}\n{text[:_NOTES_PER_PAGE]}")
        return "\n\n".join(notes)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.warning("Pinterest article: no Wikipedia notes for %r: %s", query, type(exc).__name__)
        return ""


def _numbers(text: str) -> set[str]:
    return {number.replace(",", "") for number in _NUMBER_RE.findall(text)}


def keep_supported_sentences(article: str, sources: str) -> str:
    """`article` without the sentences that hold a number or year missing from `sources`."""
    known = _numbers(sources)
    decades = {f"{number[:3]}0" for number in known if len(number) == 4 and number.isdigit()}
    paragraphs = []
    for paragraph in re.split(r"\n\s*\n", article.strip()):
        kept = [sentence for sentence in _SENTENCE_RE.split(paragraph.strip()) if _numbers(sentence) <= known | decades]
        if kept:
            paragraphs.append(" ".join(kept))
    return "\n\n".join(paragraphs)


def drop_photo_talk(article: str) -> str:
    """`article` without sentences that describe the photo ("X is pictured with Y") instead of telling the story."""
    paragraphs = []
    for paragraph in re.split(r"\n\s*\n", article.strip()):
        kept = [sentence for sentence in _SENTENCE_RE.split(paragraph.strip()) if not _PHOTO_TALK_RE.search(sentence)]
        if kept:
            paragraphs.append(" ".join(kept))
    return "\n\n".join(paragraphs)


def _parse_article(raw: str) -> str:
    from app.services.pinterest_identify import last_json_object

    answer = last_json_object(raw, "article")
    text = str((answer or {}).get("article") or "").strip()
    if not text:
        raise ValueError("no article in the reply")
    return text


def _generate(prompt: str, fanpage_id: int) -> str:
    from app.services.chatgpt_chain import answers

    for _provider, article in answers(prompt, _parse_article, context="pinterest_article", fanpage_id=fanpage_id):
        return article
    raise RuntimeError("no model wrote an article")


def article_language(language: str, country: str | None) -> str:
    """Language name for the prompt; English pages outside North America get British spelling."""
    if language.lower() not in ("en", "english"):
        return language
    return "American English" if (country or "").upper() in ("US", "CA") else "British English"


def write_article(*, title: str, description: str, niche: str, language: str, fanpage_id: int) -> str | None:
    """The article, or None when it could not be written from real facts."""
    notes = wikipedia_notes(title)
    if not notes:
        return None
    try:
        article = _generate(
            _PROMPT.format(niche=niche, title=title, description=description, notes=notes, language=language), fanpage_id,
        )
    except Exception as exc:
        logger.warning("Pinterest article failed for %r: %s", title, exc)
        return None
    checked = drop_photo_talk(keep_supported_sentences(article, f"{title}\n{description}\n{notes}"))
    words = len(checked.split())
    if words < _MIN_WORDS:
        logger.warning("Pinterest article for %r dropped: only %d words are backed by the notes", title, words)
        return None
    return checked


def with_hashtags_of(article: str, short_caption: str) -> str:
    """The article followed by the hashtags that close the short caption."""
    tail = _HASHTAG_TAIL_RE.search(short_caption or "")
    return f"{article}\n\n{tail.group(0).strip()}" if tail else article
