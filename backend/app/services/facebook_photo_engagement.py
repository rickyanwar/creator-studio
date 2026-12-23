"""Public Facebook photo engagement reader via 9Router Jina Reader.

Fetches and parses public post HTML for a Gallery photo candidate to verify
attached-photo ownership and extract exact Likes, Comments, and Reactions
counts from preloaded ``script[data-sjs][type="application/json"]`` payloads.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup
from redis.exceptions import RedisError

from app.config import get_settings

logger = logging.getLogger(__name__)

_DIGITS_RE = re.compile(r"[0-9]+")
_OWNER_RE = re.compile(r"[A-Za-z0-9.]+")

_FACEBOOK_HOSTS = frozenset({"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com"})
_RESERVED_FB_SEGMENTS = frozenset({
    "profile.php", "people", "photo", "photo.php", "permalink.php", "story.php", "posts",
    "login", "login.php", "checkpoint", "recover", "share", "sharer.php", "dialog",
    "groups", "events", "watch", "reel", "reels", "marketplace", "gaming",
})
_LOGIN_TITLES = frozenset({
    "log in", "login", "log in to facebook", "log into facebook",
    "facebook - log in or sign up", "login required", "security check required",
    "content not found", "page not found",
})
# Excluded during story traversal so nested comment or suggested-story nodes never
# supply photo ownership or metrics; UFI comment totals are read directly below.
_FORBIDDEN_SUBTREE_KEYS = frozenset({
    "attached_story", "comments", "comment_rendering_instance",
    "comment_rendering_instance_for_feed_location", "comment_list_renderer",
    "display_comments", "interesting_top_level_comments", "recommended_stories", "related_stories",
})
_LIKE_REACTION_ID = "1635855486666999"
_PG_INT_MAX = 2_147_483_647
_MAX_COUNT_DIGITS = len(str(_PG_INT_MAX))

_POSITIVE_CACHE_TTL_SECONDS = 60 * 60
_NEGATIVE_CACHE_TTL_SECONDS = 15 * 60
_CLAIM_TTL_SECONDS = 280  # must outlive five 50s fetch attempts below
_REDIS_SOCKET_TIMEOUT_SECONDS = 1.0
_FETCH_TIMEOUT_SECONDS = 50.0
_FETCH_ATTEMPTS = 5  # a timeout or a login wall is retried (owner 2026-12-23)
_CACHE_KEY_PREFIX = "fb_photo_engagement:v1"
_CLAIM_KEY_PREFIX = "fb_photo_engagement:lock:v1"
_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"

_CACHE_HIT = "hit"
_CACHE_MISS = "miss"
_REDIS_ERRORS = (RedisError, OSError)
_REDIS_CONNECT_ERRORS = (RedisError, OSError, ValueError)
_CLAIM_RELEASE_ERRORS = (RedisError, OSError, NotImplementedError)
_TRANSIENT_FETCH_ERRORS = (httpx.HTTPError, RuntimeError, ValueError, OSError)


@dataclass(frozen=True)
class FacebookPhotoEngagement:
    post_url: str
    likes: int | None
    comments: int | None
    reactions: int | None


def _exact_id_str(val: object) -> str | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return str(val) if val >= 0 else None
    if isinstance(val, str):
        return val.strip() or None
    return None


def _parse_exact_count(val: object, *, allow_str: bool = True) -> int | None:
    """Parse an exact non-negative signed 32-bit integer count; rejects bools and abbreviations."""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if 0 <= val <= _PG_INT_MAX else None
    if allow_str and isinstance(val, str):
        cleaned = val.strip()
        if len(cleaned) <= _MAX_COUNT_DIGITS and _DIGITS_RE.fullmatch(cleaned):
            parsed = int(cleaned)
            return parsed if parsed <= _PG_INT_MAX else None
    return None


def _is_valid_owner_segment(owner: str) -> bool:
    if not owner or ".." in owner or not owner.strip(".") or not _OWNER_RE.fullmatch(owner):
        return False
    lowered = owner.lower()
    return lowered not in _RESERVED_FB_SEGMENTS and lowered not in _FACEBOOK_HOSTS


def _parse_fb_url(raw_url: object) -> tuple[list[str], str] | None:
    """Validate an HTTP(S) Facebook URL without userinfo, ports, or malformed-port errors."""
    if not isinstance(raw_url, str):
        return None
    raw = raw_url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or parsed.netloc.lower() not in _FACEBOOK_HOSTS:
        return None
    return [p for p in parsed.path.strip("/").split("/") if p], parsed.query


def _extract_owner(raw_ref: object, *, allow_bare: bool = False) -> tuple[str, bool] | None:
    """Extract `(validated_owner, is_numeric)` from a Facebook URL or optional bare owner."""
    if not isinstance(raw_ref, str):
        return None
    raw = raw_ref.strip()
    if not raw:
        return None
    if "://" in raw or ":" in raw:
        parsed = _parse_fb_url(raw)
        if parsed is None or not parsed[0]:
            return None
        parts, query = parsed
        if parts[0] == "profile.php":
            if len(parts) != 1:
                return None
            ids = [v.strip() for v in parse_qs(query).get("id", []) if v.strip()]
            return (ids[0], True) if len(set(ids)) == 1 and _DIGITS_RE.fullmatch(ids[0]) else None
        if parts[0] == "people":
            if len(parts) < 3 or parts[1] in {"", ".", ".."} or not _DIGITS_RE.fullmatch(parts[2]):
                return None
            return parts[2], True
        owner = parts[0]
    elif allow_bare:
        owner = raw
    else:
        return None
    return (owner, bool(_DIGITS_RE.fullmatch(owner))) if _is_valid_owner_segment(owner) else None


def _normalize_canonical_post_url(raw_url: object) -> tuple[str, str, str] | None:
    """Normalize a Facebook post URL to `https://www.facebook.com/<owner>/posts/<post_id>`."""
    parsed = _parse_fb_url(raw_url)
    if parsed is None:
        return None
    parts, _ = parsed
    if len(parts) == 3 and parts[1] == "posts" and _DIGITS_RE.fullmatch(parts[2]):
        owner, post_id = parts[0], parts[2]
    elif len(parts) == 4 and parts[1] == "posts" and parts[2] not in {"", ".", ".."} and _DIGITS_RE.fullmatch(parts[3]):
        owner, post_id = parts[0], parts[3]
    else:
        return None
    if not _is_valid_owner_segment(owner):
        return None
    return f"https://www.facebook.com/{owner}/posts/{post_id}", owner, post_id


def _parse_input_target(page_url: object, photo_id: object) -> tuple[str, bool, str] | None:
    if not isinstance(photo_id, str):
        return None
    pid = photo_id.strip()
    if not _DIGITS_RE.fullmatch(pid):
        return None
    source = _extract_owner(page_url, allow_bare=True)
    return (source[0], source[1], pid) if source is not None else None


def _is_login_or_error_page(soup: BeautifulSoup) -> bool:
    title_el = soup.find("title")
    if not title_el:
        return False
    title_text = title_el.get_text(" ", strip=True).lower()
    return title_text in _LOGIN_TITLES or title_text.startswith((
        "log in to facebook", "log into facebook", "security check",
    ))


def _extract_canonical_post(soup: BeautifulSoup) -> tuple[str, str, str] | None:
    """Extract and cross-check `<link rel="canonical">` and `<meta property="og:url">`."""
    raw_urls = [
        tag.get(attr).strip()
        for selector, attr in (('link[rel~="canonical"]', "href"), ('meta[property="og:url"]', "content"))
        for tag in soup.select(selector)
        if isinstance(tag.get(attr), str) and tag.get(attr).strip()
    ]
    if not raw_urls:
        return None
    parsed = [_normalize_canonical_post_url(url) for url in raw_urls]
    if any(item is None for item in parsed):
        return None
    if len({(item[1].lower(), item[2]) for item in parsed if item is not None}) != 1:
        return None
    return parsed[0]


def _iter_target_story_dicts(payloads: Iterable[object], canonical_post_id: str) -> Iterator[dict]:
    """Yield story-scoped dicts for `canonical_post_id`, excluding comments and foreign/attached stories."""
    for payload in payloads:
        stack: list[tuple[object, bool]] = [(payload, False)]
        while stack:
            node, in_target = stack.pop()
            if isinstance(node, list):
                stack.extend((item, in_target) for item in reversed(node))
                continue
            if not isinstance(node, dict):
                continue
            if node.get("__typename") == "Comment":
                continue
            raw_post_id = node.get("post_id")
            if raw_post_id is not None:
                if _exact_id_str(raw_post_id) != canonical_post_id:
                    continue
                in_target = True
            if in_target:
                yield node
            for key, value in reversed(list(node.items())):
                if key not in _FORBIDDEN_SUBTREE_KEYS:
                    stack.append((value, in_target))


def _story_has_attached_photo(story_dicts: list[dict], photo_id: str) -> bool:
    for d in story_dicts:
        attachments = d.get("attachments")
        if not isinstance(attachments, list):
            continue
        for att in attachments:
            if not isinstance(att, dict):
                continue
            containers = [att]
            styles = att.get("styles")
            if isinstance(styles, dict) and isinstance(styles.get("attachment"), dict):
                containers.append(styles["attachment"])
            for c in list(containers):
                for sub_key in ("all_subattachments", "subattachments"):
                    sub = c.get(sub_key)
                    if isinstance(sub, dict) and isinstance(sub.get("nodes"), list):
                        containers.extend(n for n in sub["nodes"] if isinstance(n, dict))
            if any(
                isinstance(item.get(k), dict) and _exact_id_str(item[k].get("id")) == photo_id
                for item in containers
                for k in ("media", "target")
            ):
                return True
    return False


def _validate_story_ownership(
    story_dicts: list[dict],
    source_owner: str,
    source_is_numeric: bool,
    canonical_owner: str,
    canonical_post_id: str,
) -> bool:
    actor_ids: set[str] = set()
    numeric_actor_owners: set[str] = set()
    username_actor_owners: set[str] = set()

    for d in story_dicts:
        if "post_id" in d or d.get("__typename") == "Story":
            for url_key in ("url", "permalink_url", "wwwURL"):
                norm = _normalize_canonical_post_url(d.get(url_key))
                if norm is not None and (
                    norm[2] != canonical_post_id or norm[1].lower() != canonical_owner.lower()
                ):
                    return False

        actors = d.get("actors")
        if not isinstance(actors, list):
            continue
        for actor in actors:
            if not isinstance(actor, dict):
                continue
            aid = _exact_id_str(actor.get("id"))
            if aid and _DIGITS_RE.fullmatch(aid):
                actor_ids.add(aid)
            for url_key in ("url", "uri"):
                extracted = _extract_owner(actor.get(url_key))
                if extracted is not None:
                    a_owner, a_is_num = extracted
                    (numeric_actor_owners if a_is_num else username_actor_owners).add(
                        a_owner if a_is_num else a_owner.lower()
                    )

    if source_is_numeric:
        if actor_ids and source_owner not in actor_ids:
            return False
        if numeric_actor_owners and source_owner not in numeric_actor_owners:
            return False
        if not _DIGITS_RE.fullmatch(canonical_owner) and username_actor_owners:
            return canonical_owner.lower() in username_actor_owners
        return True
    return not username_actor_owners or source_owner.lower() in username_actor_owners


def _reaction_identity(node: object) -> tuple[bool, str | None]:
    if not isinstance(node, dict):
        return False, None
    nid = _exact_id_str(node.get("id"))
    rtype = node.get("reaction_type")
    rtype_norm = rtype.strip().upper() if isinstance(rtype, str) and rtype.strip() else None
    name_norm = next(
        (node[k].strip().lower() for k in ("localized_name", "name")
         if isinstance(node.get(k), str) and node[k].strip()),
        None,
    )
    is_like = rtype_norm == "LIKE" if rtype_norm is not None else (nid == _LIKE_REACTION_ID or name_norm == "like")
    key = f"id:{nid}" if nid else (f"type:{rtype_norm}" if rtype_norm else (f"name:{name_norm}" if name_norm else None))
    return is_like, key


def _parse_top_reactions(feedback: dict, total_reactions: int | None) -> tuple[int | None, bool, bool]:
    """Return `(explicit_like, like_unreadable, proves_zero_likes)` for one feedback block."""
    top_reactions = feedback.get("top_reactions")
    edges = top_reactions.get("edges") if isinstance(top_reactions, dict) else None
    all_identified = edges is None or isinstance(edges, list)
    like_val: int | None = None
    like_unreadable = False
    non_like: dict[str, int] = {}
    consistent = True

    if isinstance(edges, list):
        for edge in edges:
            if not isinstance(edge, dict):
                all_identified = False
                continue
            is_like, key = _reaction_identity(edge.get("node"))
            count = _parse_exact_count(edge.get("reaction_count"))
            if is_like:
                if count is None or (like_val is not None and like_val != count):
                    like_unreadable = True
                else:
                    like_val = count
            elif key is None or count is None:
                all_identified = False
            elif key in non_like and non_like[key] != count:
                consistent = False
            else:
                non_like[key] = count

    proves_zero = (
        like_val is None
        and not like_unreadable
        and all_identified
        and consistent
        and total_reactions is not None
        and sum(non_like.values()) == total_reactions
    )
    return like_val, like_unreadable, proves_zero


def _collect_ufi_metrics(story_dicts: list[dict]) -> tuple[int | None, int | None, int | None]:
    """Extract conflict-checked `(likes, comments, reactions)` from target story UFI nodes."""
    reaction_values: set[int] = set()
    like_values: set[int] = set()
    comment_values: set[int] = set()
    like_unreadable = False

    for d in story_dicts:
        ftwc = d.get("feedback_target_with_context")
        if not isinstance(ftwc, dict):
            continue
        summary = ftwc.get("comet_ufi_summary_and_actions_renderer")
        feedback = summary.get("feedback") if isinstance(summary, dict) else None
        if not isinstance(summary, dict) or not isinstance(feedback, dict):
            continue

        rc = feedback.get("reaction_count")
        r_val = _parse_exact_count(rc.get("count")) if isinstance(rc, dict) else None
        if r_val is not None:
            reaction_values.add(r_val)

        like_val, block_unreadable, proves_zero = _parse_top_reactions(feedback, r_val)
        if like_val is not None:
            like_values.add(like_val)
        elif proves_zero:
            like_values.add(0)
        if block_unreadable:
            like_unreadable = True

        for container in (feedback, summary, ftwc):
            for cri_key in ("comment_rendering_instance", "comment_rendering_instance_for_feed_location"):
                cri = container.get(cri_key)
                comments_obj = cri.get("comments") if isinstance(cri, dict) else None
                if isinstance(comments_obj, dict) and "total_count" in comments_obj:
                    c_val = _parse_exact_count(comments_obj.get("total_count"))
                    if c_val is not None:
                        comment_values.add(c_val)

    reactions = next(iter(reaction_values)) if len(reaction_values) == 1 else None
    likes = next(iter(like_values)) if (len(like_values) == 1 and not like_unreadable) else None
    comments = next(iter(comment_values)) if len(comment_values) == 1 else None
    if likes is not None and any(likes > total for total in reaction_values):
        likes = None
        if reactions is not None:
            reactions = None
    return likes, comments, reactions


def _iter_sjs_payloads(soup: BeautifulSoup) -> Iterator[object]:
    for script in soup.select('script[type="application/json"][data-sjs]'):
        raw = script.string if script.string is not None else script.get_text()
        if raw:
            try:
                yield json.loads(raw)
            except (ValueError, TypeError, RecursionError):
                continue


def parse_photo_engagement(html: str, photo_id: str, page_url: str) -> FacebookPhotoEngagement | None:
    """Parse and verify engagement metrics for a Facebook photo from public post HTML."""
    target = _parse_input_target(page_url, photo_id)
    if target is None or not isinstance(html, str) or not html.strip():
        return None
    source_owner, source_is_numeric, pid = target

    soup = BeautifulSoup(html, "lxml")
    if _is_login_or_error_page(soup):
        return None
    canonical = _extract_canonical_post(soup)
    if canonical is None:
        return None
    canonical_post_url, canonical_owner, canonical_post_id = canonical

    if not source_is_numeric and canonical_owner.lower() != source_owner.lower():
        return None
    if source_is_numeric and _DIGITS_RE.fullmatch(canonical_owner) and canonical_owner != source_owner:
        return None

    story_dicts = list(_iter_target_story_dicts(_iter_sjs_payloads(soup), canonical_post_id))
    if not story_dicts or not _story_has_attached_photo(story_dicts, pid):
        return None
    if not _validate_story_ownership(
        story_dicts, source_owner, source_is_numeric, canonical_owner, canonical_post_id,
    ):
        return None

    likes, comments, reactions = _collect_ufi_metrics(story_dicts)
    if likes is None and comments is None and reactions is None:
        return None
    return FacebookPhotoEngagement(
        post_url=canonical_post_url, likes=likes, comments=comments, reactions=reactions,
    )


def _redis_client():
    import redis

    return redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_connect_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
    )


def _read_cache(client, cache_key: str) -> tuple[str, FacebookPhotoEngagement | None]:
    if client is None:
        return _CACHE_MISS, None
    try:
        raw = client.get(cache_key)
    except _REDIS_ERRORS:
        return _CACHE_MISS, None
    if not isinstance(raw, str) or not raw:
        return _CACHE_MISS, None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return _CACHE_MISS, None
    if not isinstance(data, dict):
        return _CACHE_MISS, None
    status = data.get("status")
    if status == "miss":
        return _CACHE_HIT, None
    if status != "ok":
        return _CACHE_MISS, None
    norm = _normalize_canonical_post_url(data.get("post_url"))
    if norm is None:
        return _CACHE_MISS, None
    counts: list[int | None] = []
    for field in ("likes", "comments", "reactions"):
        val = data.get(field)
        if val is None:
            counts.append(None)
        else:
            parsed = _parse_exact_count(val, allow_str=False)
            if parsed is None:
                return _CACHE_MISS, None
            counts.append(parsed)
    likes, comments, reactions = counts
    if (likes is None and comments is None and reactions is None) or (
        likes is not None and reactions is not None and likes > reactions
    ):
        return _CACHE_MISS, None
    return _CACHE_HIT, FacebookPhotoEngagement(norm[0], likes, comments, reactions)


def _write_cache(client, cache_key: str, result: FacebookPhotoEngagement | None) -> None:
    if client is None:
        return
    payload = (
        json.dumps({
            "status": "ok",
            "post_url": result.post_url,
            "likes": result.likes,
            "comments": result.comments,
            "reactions": result.reactions,
        })
        if result is not None
        else json.dumps({"status": "miss"})
    )
    ttl = _POSITIVE_CACHE_TTL_SECONDS if result is not None else _NEGATIVE_CACHE_TTL_SECONDS
    try:
        client.set(cache_key, payload, ex=ttl)
    except _REDIS_ERRORS:
        logger.debug("Facebook photo engagement: cache write failed (non-fatal)", exc_info=True)


def _release_claim(client, lock_key: str, token: str) -> None:
    if client is None:
        return
    eval_fn = getattr(client, "eval", None)
    if not callable(eval_fn):
        return
    # Token-checked Lua release only; if unavailable, the short claim TTL expires safely.
    try:
        eval_fn(_RELEASE_LUA, 1, lock_key, token)
    except _CLAIM_RELEASE_ERRORS:
        logger.debug("Facebook photo engagement: claim release failed (non-fatal)", exc_info=True)


def _fetch_post_html(post_route: str) -> str:
    """Fetch the compact post page; only a timeout or a login wall is retried, any other error goes to the caller."""
    from app.services.facebook_photo_compact import COMPACT_POST_FORMAT, decode_compact_post_html
    from app.services.image_downloader import _9router_fetch

    for attempt in range(1, _FETCH_ATTEMPTS + 1):
        try:
            raw = _9router_fetch(
                post_route,
                context="facebook_photo_engagement",
                response_format=COMPACT_POST_FORMAT,
                provider="jina-reader",
                timeout=_FETCH_TIMEOUT_SECONDS,
            )
        except httpx.TimeoutException:
            if attempt == _FETCH_ATTEMPTS:
                raise
            logger.info("Facebook photo engagement: attempt %d timed out, retrying %s", attempt, post_route)
            continue
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422 or attempt == _FETCH_ATTEMPTS:
                raise
            logger.info("Facebook photo engagement: attempt %d hit the login wall, retrying %s", attempt, post_route)
            continue

        html = decode_compact_post_html(raw)
        if html or attempt == _FETCH_ATTEMPTS:
            return html
        logger.info("Facebook photo engagement: attempt %d hit the login wall, retrying %s", attempt, post_route)
    raise RuntimeError("no fetch attempt was made")


def fetch_photo_engagement(page_url: str, photo_id: str, *, fresh: bool = False) -> FacebookPhotoEngagement | None:
    """Fetch public Facebook photo engagement with bounded Redis cache and single-flight claim.

    `fresh` ignores the cached value (a re-check needs the current number) but still stores the new one."""
    from app.services.image_downloader import WebFetchUnavailable

    target = _parse_input_target(page_url, photo_id)
    if target is None:
        return None
    source_owner, _, pid = target

    post_route = f"https://www.facebook.com/{source_owner}/posts/{pid}"
    normalized_owner = source_owner.lower()
    cache_key = f"{_CACHE_KEY_PREFIX}:{normalized_owner}:{pid}"
    lock_key = f"{_CLAIM_KEY_PREFIX}:{normalized_owner}:{pid}"

    try:
        client = _redis_client()
    except _REDIS_CONNECT_ERRORS:
        client = None

    if not fresh:
        status, cached = _read_cache(client, cache_key)
        if status == _CACHE_HIT:
            return cached

    token = uuid.uuid4().hex
    try:
        acquired = bool(client.set(lock_key, token, nx=True, ex=_CLAIM_TTL_SECONDS)) if client is not None else None
    except _REDIS_ERRORS:
        acquired = None

    if acquired is False:
        # Concurrent owner holds the claim; skip without polling so caller retries later.
        return None

    if acquired is True and not fresh:
        status, cached = _read_cache(client, cache_key)
        if status == _CACHE_HIT:
            _release_claim(client, lock_key, token)
            return cached

    try:
        from app.services import facebook_direct_fetch

        result = None
        direct_html = facebook_direct_fetch.fetch_facebook_html(post_route)
        if direct_html:
            result = parse_photo_engagement(direct_html, pid, page_url)
            if result is not None:
                facebook_direct_fetch.record_parse_hit()

        if result is None:
            try:
                html = _fetch_post_html(post_route)
            except WebFetchUnavailable:
                raise
            except _TRANSIENT_FETCH_ERRORS as exc:
                logger.warning(
                    "Facebook photo engagement: live fetch failed for %s/%s (%s)",
                    source_owner, pid, type(exc).__name__,
                )
                return None

            result = parse_photo_engagement(html, pid, page_url)
        _write_cache(client, cache_key, result)
        return result
    finally:
        if acquired is True:
            _release_claim(client, lock_key, token)
