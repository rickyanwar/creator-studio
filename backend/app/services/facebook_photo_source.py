"""Mode 6 (Facebook photo source) — turns new photos from a curated Facebook
page's public `/photos` grid into staged FacebookPhotoIdea rows, consumed
FIFO by app/tasks/facebook_photo.py on the fanpage's own pacing.

Vision extracts each photo's text and decides the card type
(news/quote/discussion). Accepted originals are retained for source-card
rendering; rejected downloads are deleted.

The public grid embeds a signed viewer image, photo ID and accessibility
caption for each photo. Facebook keeps post captions behind login; public
post engagement (Likes, comments, reactions) can be read separately via
app.services.facebook_photo_engagement when a source configures minimum_likes.
"""

import io
import json
import logging
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup
from PIL import Image
from sqlalchemy.exc import IntegrityError

from app.services.fanpage_language import fanpage_language, language_name

logger = logging.getLogger(__name__)

# A Facebook CDN photo can be well under a typical gallery-keyword floor —
# these are page-authored graphics, not high-res editorial photography, so
# the floor is deliberately low (mirrors Pinterest's _MIN_SIZE reasoning).
_MIN_SIZE = (300, 300)
_CANDIDATES_PER_TICK = 5

# Crop rectangle in a CDN transform, for example c0.89.1080.1080a_dst-jpg.
_CDN_CROP_RE = re.compile(r"(?:^|_)c\d+\.\d+\.\d+\.\d+a?(?:_|$)")


@dataclass(frozen=True)
class FacebookPhotoCandidate:
    fbid: str
    image_url: str
    alt_text: str
    viewer_size: tuple[int, int] | None = None


@dataclass(frozen=True)
class _DownloadedPhoto:
    source_url: str
    local_path: str
    filename: str
    width: int
    height: int


_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


def _download_photo(url: str, dest_dir: Path, min_size: tuple[int, int]) -> "_DownloadedPhoto | None":
    """Download+validate one photo, deliberately WITHOUT
    image_downloader._fetch_and_store's shared classify_and_gate_image call
    — that gate explicitly rejects "graphics/text overlays" (see its
    docstring), which is exactly what Mode 6's source photos ARE (meme/
    debate-bait graphics, not clean editorial photography). Real incident,
    2026-09-24: reusing _fetch_and_store as-is silently rejected every
    single real candidate from gpfansglobal for this reason — confirmed via
    a direct throwaway test, not assumed. services.facebook_content_classifier
    is this pipeline's own equivalent usability gate (content-appropriate
    for graphics, rejects "other"), so no second AI gate is needed here."""
    key = url.split("?", 1)[0]
    try:
        resp = httpx.get(url, headers={"User-Agent": _UA}, timeout=20.0, follow_redirects=True)
        resp.raise_for_status()
        img = Image.open(io.BytesIO(resp.content))
        img.load()
    except Exception as exc:
        logger.debug("Facebook photo: download failed %s (%s)", key, type(exc).__name__)
        return None

    min_w, min_h = min_size
    if img.width < min_w or img.height < min_h:
        logger.debug("Facebook photo: skipping %s — %dx%d below min %dx%d", key, img.width, img.height, min_w, min_h)
        return None

    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    path = dest_dir / filename
    try:
        img.convert("RGB").save(path, format="JPEG", quality=90)
    except Exception as exc:
        logger.warning("Facebook photo: failed to save %s: %s", key, exc)
        return None

    return _DownloadedPhoto(source_url=key, local_path=str(path), filename=filename, width=img.width, height=img.height)


def _photos_url(page_url_or_username: str) -> str:
    raw = (page_url_or_username or "").strip()
    if not raw:
        raise ValueError("empty Facebook page reference")
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if parsed.hostname not in {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"}:
            raise ValueError("not a Facebook page URL")
        parts = parsed.path.strip("/").split("/")
        if parts[0] == "profile.php":
            page_id = parse_qs(parsed.query).get("id", [""])[0]
            if not re.fullmatch(r"[0-9]+", page_id):
                raise ValueError("invalid Facebook profile id")
            return f"https://www.facebook.com/profile.php?id={page_id}&sk=photos"
        if parts[0] == "people":
            if len(parts) < 3 or not parts[1] or not re.fullmatch(r"[0-9]+", parts[2]):
                raise ValueError("invalid Facebook people URL")
            return f"https://www.facebook.com/people/{parts[1]}/{parts[2]}/?sk=photos"
        username = parts[0]
    else:
        username = raw
    if not re.fullmatch(r"[A-Za-z0-9.]+", username) or username in {"profile.php", "people"}:
        raise ValueError(f"could not extract a page username from {page_url_or_username!r}")
    return f"https://www.facebook.com/{username}/photos"


_MARKER_PREFIX = "facebook_photo:"

# ── S9: helper to build the canonical Facebook photo URL from an fbid ────────

def fbid_to_url(fbid: str | None) -> str | None:
    """Return ``https://www.facebook.com/photo/?fbid=<fbid>`` or None when
    *fbid* is falsy (None / empty string).  Used by _enrich_job to surface a
    source link for Mode-6 (facebook_recreate) jobs in History.
    """
    if not fbid:
        return None
    return f"https://www.facebook.com/photo/?fbid={fbid}"


def _seen_fbids(db, fanpage_id: int) -> set[str]:
    """fbids already evaluated (accepted or rejected). Keyed on the fbid —
    parsed from each grid entry's permalink — NOT the image URL: Facebook
    serves the same photo from a different CDN host depending on where the
    fetch lands (scontent.fcrk1-5 / .fbog11-1 / .fcai19-2 …). Found
    2026-09-26: URL-keyed dedup re-imported the same Sport Opus photos up to
    3× (30 markers for 19 distinct photos), producing duplicate posts."""
    from app.models.gallery import GalleryImage

    rows = db.query(GalleryImage.keyword).filter(GalleryImage.source_engine == "facebook_photo").all()
    seen = set()
    for (keyword,) in rows:
        if not keyword or not keyword.startswith(_MARKER_PREFIX):
            continue
        marker = keyword[len(_MARKER_PREFIX):]
        if ":" not in marker:
            seen.add(marker)  # Legacy global history still blocks every fanpage.
        elif marker.startswith(f"{fanpage_id}:"):
            seen.add(marker.split(":", 1)[1])
    return seen


_FETCH_ATTEMPTS = 5


def _photo_grid_nodes(payload: object) -> Iterator[dict]:
    match payload:
        case {
            "__typename": "TimelineAppCollectionPhotosRenderer",
            "collection": {"pageItems": {"edges": list(edges)}},
        }:
            for edge in edges:
                match edge:
                    case {"node": {"node": {"__typename": "Photo"} as photo}}:
                        yield photo
        case dict():
            for value in payload.values():
                yield from _photo_grid_nodes(value)
        case list():
            for value in payload:
                yield from _photo_grid_nodes(value)


def _is_viewer_cdn_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
    except ValueError:
        return False
    if parsed.scheme != "https" or not (host == "fbcdn.net" or host.endswith(".fbcdn.net")):
        return False
    query = parse_qs(parsed.query)
    return not any(
        _CDN_CROP_RE.search(value)
        for key in ("stp", "cstp", "ctp")
        for value in query.get(key, ())
    )


def _parse_grid_candidates(html: str) -> list[FacebookPhotoCandidate]:
    """Read the signed viewer image from each photo in the public grid payload."""
    candidates = []
    soup = BeautifulSoup(html, "lxml")
    for script in soup.select('script[type="application/json"][data-sjs]'):
        raw = script.string
        if not raw or '"viewer_image"' not in raw:
            continue
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        for photo in _photo_grid_nodes(payload):
            match photo:
                case {
                    "id": str(fbid),
                    "viewer_image": {"uri": str(url), "width": int(width), "height": int(height)},
                }:
                    if not re.fullmatch(r"[0-9]+", fbid) or min(width, height) <= 0 or not _is_viewer_cdn_url(url):
                        continue
                    alt = photo.get("accessibility_caption")
                    candidates.append(FacebookPhotoCandidate(
                        fbid=fbid, image_url=url, alt_text=alt.strip() if isinstance(alt, str) else "",
                        viewer_size=(width, height),
                    ))
    return candidates


def fetch_photo_candidates(
    page_url: str, limit: int = _CANDIDATES_PER_TICK, skip_fbids: set[str] | None = None,
) -> list[FacebookPhotoCandidate]:
    """Read the public grid directly from the server IP, else via compact Jina; return up to `limit` unseen viewer images."""
    from app.services import facebook_direct_fetch
    from app.services.facebook_photo_compact import COMPACT_GRID_FORMAT, decode_compact_grid_html
    from app.services.image_downloader import _9router_fetch

    if limit <= 0:
        return []
    base = _photos_url(page_url)

    candidates = []
    direct_html = facebook_direct_fetch.fetch_facebook_html(base)
    if direct_html:
        candidates = _parse_grid_candidates(direct_html)
        if candidates:
            facebook_direct_fetch.record_parse_hit()
            logger.info("Facebook photo: %s read directly (%d photos)", base, len(candidates))
        else:
            facebook_direct_fetch.record_parse_miss()

    if not candidates:
        separator = "&" if "?" in base else "?"
        for attempt in range(1, _FETCH_ATTEMPTS + 1):
            try:
                raw = _9router_fetch(
                    f"{base}{separator}_cb={uuid.uuid4().hex[:10]}",
                    context="facebook_photo_source",
                    provider="jina-reader",
                    response_format=COMPACT_GRID_FORMAT,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 422:
                    logger.info("Facebook photo: %s attempt %d hit the login wall (HTTP 422)", base, attempt)
                    continue
                raise
            html = decode_compact_grid_html(raw)
            candidates = _parse_grid_candidates(html)
            if candidates:
                break
            logger.info("Facebook photo: %s attempt %d had no viewer images (%d chars)", base, attempt, len(html))
        else:
            logger.warning("Facebook photo: %s returned no viewer images after %d attempts", base, _FETCH_ATTEMPTS)
            return []

    seen_fbids = set(skip_fbids or ())
    out = []
    for candidate in candidates:
        if candidate.fbid in seen_fbids:
            continue
        seen_fbids.add(candidate.fbid)
        out.append(candidate)
        if len(out) >= limit:
            break
    return out


_PHOTO_PEOPLE_MIN_CONFIDENCE = 0.8


def _photo_fields(desc: dict | None) -> dict | None:
    """Idea fields for a plain photo from describe_image_for_caption's dict.
    None when there is no usable description."""
    if not isinstance(desc, dict):
        return None
    description = (desc.get("description") or "").strip()
    if not description:
        return None

    people_names = []
    raw_people = desc.get("people")
    if isinstance(raw_people, list):
        for item in raw_people:
            if isinstance(item, dict):
                name = item.get("name")
                conf = item.get("confidence")
                if isinstance(name, str) and name.strip() and isinstance(conf, (int, float)) and conf >= _PHOTO_PEOPLE_MIN_CONFIDENCE:
                    people_names.append(name.strip())
            elif isinstance(item, str) and item.strip():
                people_names.append(item.strip())
    people_or_none = ", ".join(people_names) if people_names else None

    visible_raw = (desc.get("visible_text") or "").strip()
    visible_or_none = visible_raw or None

    return {
        "design_title": description,
        "design_subtitle": people_or_none,
        "design_caption": visible_or_none,
    }


def _idea_fields(ctype: str, cls: dict) -> dict | None:
    """Map a classification onto the idea's design fields, per each template
    pool's render contract. None when the category isn't usable (other, or a
    required field came back empty; plain photos for direct sources use _photo_fields)."""
    if ctype == "news" and cls["headline"]:
        return {"design_title": cls["headline"], "design_subtitle": None, "design_caption": None}
    if ctype == "quote" and cls["quote"] and cls["speaker"]:
        # Mode 2 quote-card convention (see news_copywriter's quote prompt):
        # the bare quote is the title, the speaker is the name-badge subtitle.
        return {"design_title": cls["quote"], "design_subtitle": cls["speaker"], "design_caption": None}
    if ctype == "discussion" and cls["question"]:
        return {
            "design_title": cls["question"],
            "design_subtitle": cls["label"],
            "design_caption": cls["subject_name"] or None,
        }
    return None


def _clean_line(text: str) -> str:
    return (text or "").strip().strip('"“”').strip()


def _localize_discussion(text: str, fanpage) -> str:
    """Discussion counterpart of ig_recreate's _rewrite_news_title /
    _translate_quote: keep the SAME debate (names, facts, framing) and only
    localize/tighten it. Mode 4's own copywriter (generate_discussion_copy's
    evergreen prompt) is deliberately not reused — it forces a pure-opinion
    rewrite with no facts, which would drift away from what the source
    page actually asked."""
    from app.services.ai_caption import generate_caption
    from app.services.news_copywriter import _DISCUSSION_MAX_QUESTION_CHARS

    lang = fanpage_language(fanpage)
    prompt = (
        f'Rewrite this fan-debate line for the Facebook page "{fanpage.name}".\n'
        f'LINE: "{text}"\n'
        f"- Language: {language_name(lang)}\n"
        f"- Keep the same debate, names and facts — do not add anything new.\n"
        f"- Keep its form (a question stays a question) and make it punchy.\n"
        f"- Normal sentence case, NOT all caps.\n"
        f"- Max {_DISCUSSION_MAX_QUESTION_CHARS} characters. No hashtags, no emoji.\n"
        f"Output ONLY the rewritten line — no quotes, no explanation."
    )
    line, _ = generate_caption(prompt)
    return line


# The card fits long quotes by layout (card_layout.fit_long_quote). A text this long would end up too
# small to read; shortening a quote is not allowed, so such a photo is skipped.
_QUOTE_MAX_CHARS = 420
_QUOTE_MIN_SHARE = 0.6
_SENTENCE_END_RE = re.compile(r"[.!?…]+(?=\s|$)")


def _is_whole_quote(quote: str, original: str) -> bool:
    """False when the rewritten quote lost a sentence or a large part of the original."""
    sentences = len(_SENTENCE_END_RE.findall(quote.strip().rstrip(".!?…") + "."))
    wanted = len(_SENTENCE_END_RE.findall(original.strip().rstrip(".!?…") + "."))
    return sentences >= wanted and len(quote) >= _QUOTE_MIN_SHARE * len(original)


def _localize_quote(text: str, fanpage) -> str:
    """The whole quote in the fanpage's language, in normal sentence case: Facebook quote graphics are
    usually set in ALL CAPS as styling. A quote is never shortened (owner rule): when the model drops a
    sentence twice, the original wording is used."""
    from app.services.ai_caption import generate_caption

    lang = fanpage_language(fanpage)
    prompt = (
        f'Translate this quote to {language_name(lang)} for the Facebook page "{fanpage.name}".\n'
        f"QUOTE: {text}\n"
        f"- Preserve the exact meaning — do not paraphrase or embellish. If it's already in "
        f"{language_name(lang)}, keep the wording.\n"
        f"- Keep every sentence, in the same order. Never shorten, summarize or leave out a part.\n"
        f"- Write it in normal sentence case, NOT all caps — the source graphic's capitals are only styling.\n"
        f"- Do not add the speaker's name or quotation marks.\n"
        f"Output ONLY the quote — no explanation."
    )
    for _ in range(2):
        quote = _clean_line(generate_caption(prompt)[0])
        if _is_whole_quote(quote, text):
            return quote
    logger.warning("Facebook photo: the rewritten quote was not complete — using the original wording")
    return text


def _localize_title(category: str, text: str, fanpage) -> str:
    """The on-card text in the fanpage's language — mirrors ig_recreate
    (the source headline kept word for word, quote translated faithfully).
    Falls back to the extracted text if the AI returns nothing usable;
    raises on AI failure (the caller leaves the photo unseen)."""
    from app.services.source_headline import source_headline

    if category == "quote":
        out = _localize_quote(text, fanpage)
    elif category == "discussion":
        out = _localize_discussion(text, fanpage)
    else:
        out = source_headline(text, fanpage)
    return _clean_line(out) or text


def _record_seen(db, fanpage_id: int, candidate: FacebookPhotoCandidate, item: "_DownloadedPhoto"):
    """Persist the dedup marker for an evaluated photo — accepted OR rejected
    — so no later tick downloads and re-classifies it (a rejected "other"
    photo used to be re-evaluated, with a paid vision call, on every tick).
    Returns the GalleryImage, or None if a concurrent tick already recorded
    it.

    Kept ONLY as a marker: _seen_fbids reads the fbid off every
    facebook_photo row regardless of is_deleted, while is_deleted keeps every
    gallery lookup (they all filter is_deleted=False) from ever offering it
    as a design photo, and the keyword can't substring-match a subject."""
    from app.config import get_settings
    from app.models.gallery import GalleryImage

    s = get_settings()
    gi = GalleryImage(
        keyword=f"facebook_photo:{fanpage_id}:{candidate.fbid}",
        source_image_url=f"{item.source_url}#facebook_photo:{fanpage_id}:{candidate.fbid}",
        local_path=item.local_path,
        public_url=f"{s.storage_base_url.rstrip('/')}/gallery/facebook_photo/{item.filename}",
        width=item.width,
        height=item.height,
        source_engine="facebook_photo",
        label=None,
        is_used=True,
        is_deleted=True,
    )
    db.add(gi)
    try:
        db.commit()
    except IntegrityError:
        # a concurrent tick already recorded this exact photo between our
        # dedup read and this insert — same race handled the same way as
        # pinterest_source.build_idea_from_candidate.
        db.rollback()
        return None
    return gi


def is_incomplete_quote(text: str) -> bool:
    """Return True if the quote ends abruptly (e.g. on a connector word, or trailing comma/dash)."""
    if not text:
        return True
    
    text = text.strip()
    
    # 1. Ends with trailing comma/dash/colon/semicolon
    if text.endswith((",", "-", ":", ";", "—", "–")):
        return True
    
    # 2. Get the last word (strip trailing punctuation, quotes, asterisks)
    cleaned = re.sub(r'[\W_]+$', '', text).lower()
    
    connectors = {
        "but", "and", "or", "so", "because", "what", "that", "if", "when",
        "the", "a", "to", "of", "with",
        "tapi", "dan", "atau", "karena", "yang", "untuk"
    }
    
    if not cleaned:
        return True
        
    last_word = cleaned.split()[-1]
    return last_word in connectors


def build_idea_from_candidate(
    db, fanpage, candidate: FacebookPhotoCandidate, source_id: int, engagement=None,
):
    """Download one candidate photo, classify its text via vision, rewrite
    that text into the fanpage's language, and stage a pending
    FacebookPhotoIdea (recording optional verified engagement counters),
    retaining the original for source-card rendering. Returns None on any
    rejection; every rejection except a failed download/classify/rewrite
    call (all transient) is still recorded as seen."""
    from app.config import get_settings

    s = get_settings()
    niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name
    dest_dir = Path(s.storage_base_path) / "gallery" / "facebook_photo"

    if candidate.fbid in _seen_fbids(db, fanpage.id):
        return None

    from app.models.facebook_photo_sources import FacebookPhotoSource
    from app.services.fb_source_format import is_direct_photo
    source = db.query(FacebookPhotoSource).filter_by(id=source_id).first() if source_id else None
    direct = is_direct_photo(source)

    # Mode 6 accepts graphics with text, including as originals for reposts.
    item = _download_photo(candidate.image_url, dest_dir, _MIN_SIZE)
    if not item:
        return None
    try:
        if candidate.viewer_size and (item.width, item.height) != candidate.viewer_size:
            logger.warning(
                "Facebook photo: fbid=%s downloaded size %s differs from viewer size %s",
                candidate.fbid, (item.width, item.height), candidate.viewer_size,
            )
            return None
        return _build_downloaded_idea(
            db, fanpage, candidate, source_id, item, niche, s, direct=direct, engagement=engagement,
        )
    finally:
        Path(item.local_path).unlink(missing_ok=True)


def _reject_if_repeated_quote(db, fanpage_id: int, candidate, item, texts) -> bool:
    """Record the photo as seen and return True when any text repeats a recent quote."""
    from app.services.quote_dedup import find_repeated_quote

    match = find_repeated_quote(db, fanpage_id, texts)
    if not match:
        return False
    gi = _record_seen(db, fanpage_id, candidate, item)
    if gi is not None:
        logger.info("Facebook photo: fbid=%s repeats the quote of %s, skipped", candidate.fbid, match)
    return True


def _build_downloaded_idea(
    db, fanpage, candidate, source_id, item, niche, settings, direct: bool = False, engagement=None,
):
    from app.models.facebook_photo_ideas import FacebookPhotoIdea
    from app.services.facebook_content_classifier import classify_facebook_photo

    image_bytes = Path(item.local_path).read_bytes()

    try:
        cls = classify_facebook_photo(image_bytes, niche=niche, topic_filter=fanpage.facebook_photo_topic_filter)
    except Exception as exc:
        logger.warning("Facebook photo: classify failed fbid=%s fanpage %d: %s", candidate.fbid, fanpage.id, exc)
        return None

    ctype = cls["type"]
    fields = _idea_fields(ctype, cls) if cls["on_topic"] else None
    
    # S8: Quote truncation detector (H2 fix: teaser graphics end abruptly)
    if fields and ctype == "quote":
        raw_quote = cls["quote"]
        if is_incomplete_quote(raw_quote) or len(raw_quote) > _QUOTE_MAX_CHARS:
            gi = _record_seen(db, fanpage.id, candidate, item)
            if gi is not None:
                logger.info("Facebook photo: quote incomplete or longer than %d characters, skipped (raw)", _QUOTE_MAX_CHARS)
            return None
        if _reject_if_repeated_quote(db, fanpage.id, candidate, item, (raw_quote,)):
            return None

    if fields:
        try:
            localized_title = _localize_title(ctype, fields["design_title"], fanpage)
        except Exception as exc:
            logger.warning(
                "Facebook photo: rewrite failed fbid=%s fanpage %d: %s — left unseen, retried next tick",
                candidate.fbid, fanpage.id, exc,
            )
            return None
        if ctype == "quote" and is_incomplete_quote(localized_title):
            gi = _record_seen(db, fanpage.id, candidate, item)
            if gi is not None:
                logger.info("Facebook photo: quote incomplete, skipped (localized)")
            return None
        if ctype == "quote" and localized_title != cls["quote"]:
            if _reject_if_repeated_quote(db, fanpage.id, candidate, item, (cls["quote"], localized_title)):
                return None
        fields = {**fields, "design_title": localized_title}

    if not fields and direct and cls["on_topic"]:
        from app.services.caption_grounding import describe_image_for_caption
        fields = _photo_fields(describe_image_for_caption(image_bytes, niche_hint=niche))
        if not fields:
            logger.warning(
                "Facebook photo: describe failed fbid=%s fanpage %d — left unseen, retried next tick",
                candidate.fbid, fanpage.id,
            )
            return None
        ctype = "photo"

    gi = _record_seen(db, fanpage.id, candidate, item)
    if gi is None:
        return None
    if not fields:
        logger.info(
            "Facebook photo: fbid=%s classified %r%s — skipped",
            candidate.fbid, ctype, "" if cls["on_topic"] else " but off-topic for this fanpage",
        )
        return None

    retained_path = Path(settings.storage_base_path) / "facebook_photos" / str(fanpage.id) / f"{candidate.fbid}.jpg"
    retained_path.parent.mkdir(parents=True, exist_ok=True)
    Path(item.local_path).replace(retained_path)
    idea = FacebookPhotoIdea(
        fanpage_id=fanpage.id,
        source_id=source_id,
        image_local_path=str(retained_path),
        gallery_image_id=gi.id,
        category=ctype,
        status="pending",
        source_post_url=engagement.post_url if engagement is not None else None,
        source_likes=engagement.likes if engagement is not None else None,
        source_comments=engagement.comments if engagement is not None else None,
        source_reactions=engagement.reactions if engagement is not None else None,
        **fields,
    )
    db.add(idea)
    db.commit()
    logger.info(
        "Facebook photo: fanpage %d — new idea %d (%s) fbid=%s title=%r",
        fanpage.id, idea.id, ctype, candidate.fbid, idea.design_title,
    )
    return idea
