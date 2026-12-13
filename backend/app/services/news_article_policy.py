"""Pure editorial format classifier for Mode 2 news articles.

Filters out viewer/broadcast watch guides and publisher-operated fan polls
before AI copywriting while preserving official F1 and MotoGP voting,
schedules without viewing instructions, race results, and governance votes.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import unquote, urlparse

WATCH_GUIDE = "watch_guide"
FAN_POLL = "fan_poll"

_QUOTE_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u00ab": '"',
        "\u00bb": '"',
        "\u201e": '"',
        "\u2013": "-",
        "\u2014": "-",
    }
)

_TEASER_OR_SOURCE_LINE_RE = re.compile(
    r"^\s*(?:[-*\u2022\[(\s]*)"
    r"(?:"
    r"read\s+(?:more|also)|also\s+read|"
    r"related(?:\s+(?:articles?|stories?|news|links?))?|"
    r"see\s+also|recommended|up\s+next|don'?t\s+miss|more\s+on|"
    r"baca\s+(?:juga|selengkapnya)|(?:artikel|berita)\s+terkait|"
    r"lihat\s+juga|simak\s+juga|terkait|"
    r"l(?:ee|ea)\s+tambien|ver\s+tambien|relacionad[oa]s?|"
    r"noticias\s+relacionadas|te\s+puede\s+interesar|mas\s+informacion|"
    r"lire\s+aussi|a\s+lire\s+aussi|leggi\s+anche|correlati|"
    r"lesen\s+sie\s+auch|mehr\s+dazu|"
    r"source|via|credit|reference|sumber|fuente|link|url"
    r")\b\s*(?:[:\-|]|\s+https?://|\s+(?:[a-z0-9-]+\.)+[a-z]{2,}|$)"
)

_FOOTER_GIVEAWAY_RE = re.compile(
    r"\b(?:"
    r"giveaway|sweepstakes|prize\s+draw|enter\s+(?:our|the|to)\s+(?:giveaway|win)|"
    r"chance\s+to\s+win|win\s+(?:vip|signed|free)\s+\w+|"
    r"subscribe\s+to\s+our\s+newsletter|sign\s+up\s+for\s+our\s+newsletter|"
    r"follow\s+us\s+on|download\s+our\s+app|all\s+rights\s+reserved|"
    r"sorteo|undian|hadiah\s+gratis"
    r")\b"
)

_UNRELATED_VIDEO_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:watch\s+)?(?:the\s+)?video\b\s*[:\-]|"
    r"watch\s+(?:highlights|on\s+youtube)\b|"
    r"youtube\s*:"
    r")"
)

_VIDEO_URL_RE = re.compile(
    r"\b(?:youtube\.com|youtu\.be|vimeo\.com|tiktok\.com|dailymotion\.com)\b"
)

_INLINE_QUOTED_SPAN_RE = re.compile(r'"[^"\n]+"')
_INLINE_SOURCE_PAREN_RE = re.compile(
    r"[\(\[]\s*(?:source|via|credit|sumber|fuente)\s*:[^)\]\n]+[\)\]]"
)
_BARE_URL_OR_MD_LINK_LINE_RE = re.compile(
    r"^\s*(?:https?://\S+|\[[^\]]+\]\(https?://[^)]+\))\s*$"
)
_CROSS_LINK_CTA_RE = re.compile(
    r"\b(?:"
    r"(?:to\s+(?:read|see|view|check|find\s+out)|for\s+(?:the\s+)?(?:complete|full|latest|more))\b.{0,140}?\bclick\s+here|"
    r"click\s+here\b.{0,100}?\b(?:to\s+(?:read|see|view|check|find\s+out)|for\s+(?:the\s+)?(?:complete|full|more|breakdown|schedule|details|times))|"
    r"klik\s+di\s+sini\b.{0,100}?\b(?:untuk\s+(?:membaca|melihat)|jadwal|selengkapnya)|"
    r"(?:untuk\s+(?:membaca|melihat)|selengkapnya)\b.{0,120}?\bklik\s+di\s+sini|"
    r"haz\s+clic\s+aqui\b.{0,100}?\b(?:para\s+(?:leer|ver)|horarios|mas\s+detalles)|"
    r"para\s+(?:leer|ver)\b.{0,120}?\bhaz\s+clic\s+aqui"
    r")\b"
)

_RIGHTS_OR_STREAM_NEWS_RE = re.compile(
    r"\b(?:"
    r"(?:tv|television|broadcast(?:ing)?|media)\s+(?:coverage\s+)?(?:rights|deal|contract|agreement|extension|package|bid|talks)|"
    r"(?:exclusive\s+)?rights\s+to\s+(?:broadcast|air|televise|show|stream|cover)|"
    r"rights\s+(?:deal|extension|agreement)|"
    r"hak\s+siar|derechos\s+de\s+(?:tv|television|retransmision)|"
    r"(?:live\s+)?stream(?:ing)?\s+(?:outage|glitch|buffering|issue|issues|price\s+hike|subscription|crackdown|piracy)|"
    r"illegal\s+live\s+stream"
    r")\b"
)

_EXPLICIT_VIEWER_PATTERNS: tuple[str, ...] = (
    r"how\s+(?:and\s+where\s+)?to\s+watch",
    r"where\s+to\s+watch",
    r"cara\s+(?:menonton|nonton)",
    r"jadwal\s+(?:siaran|tayang)",
    r"link\s+live\s+streaming",
    r"(?:donde|como)\s+ver",
    r"(?:comment|ou)\s+regarder",
    r"(?:dove|come)\s+vedere",
)

_WATCH_GUIDE_EXTRA_PATTERNS: tuple[str, ...] = (
    # English broadcast / stream guides
    r"watch\s+part(?:y|ies)",
    r"viewing\s+(?:part(?:y|ies)|guide)",
    r"wh(?:at|ich)\s+(?:tv\s+)?channel\s+is",
    r"(?:tv|broadcast|streaming)\s+(?:guide|schedule|listings?)",
    r"(?:tv|channel)\s+and\s+(?:online\s+|live\s+)?(?:stream(?:ing)?|coverage)",
    r"tv\s*&\s*streaming",
    r"live\s+stream(?:ing)?\s+(?:guide|info|details|links?|free|online|and\s+tv|tv\s+channel|coverage|schedule)",
    r"(?:start\s+time|schedule|times?)\b.{0,50}\b(?:tv\s+channel|live\s+stream(?:ing)?|watch\s+live)",
    # Indonesian / Spanish / French / Italian / German equivalents
    r"siaran\s+langsung\b.{0,40}\b(?:tv|streaming|channel|gratis|trans7|vidio)",
    r"horarios?\s+y\s+(?:donde\s+ver|como\s+ver|tv|retransmision)",
    r"(?:guia|canales?)\s+de\s+tv",
    r"(?:en\s+)?que\s+canal",
    r"donde\s+seguir\s+(?:en\s+(?:vivo|directo)|por\s+tv)",
    r"(?:chaine|programme|diffusion)\s+tv",
    r"en\s+direct\s+a\s+la\s+tv",
    r"(?:in\s+diretta\s+tv|guida\s+tv|canale\s+tv|diretta\s+tv\s+e\s+streaming)",
    r"(?:wo|wie\s+kann\s+man)\b.{0,40}\bsehen",
    r"(?:im\s+tv\s+und\s+(?:live)?stream|livestream\s+und\s+tv|tv-ubertragung|ubertragung\s+im\s+tv)",
)
_WATCH_GUIDE_HEADLINE_ONLY_PATTERNS: tuple[str, ...] = (
    r"(?:tv|broadcast|streaming)\s+(?:coverage|channels?)",
    r"tv\s+channel",
)

_EXPLICIT_VIEWER_GUIDE_RE = re.compile(
    r"\b(?:" + "|".join(_EXPLICIT_VIEWER_PATTERNS) + r")\b"
)
_WATCH_GUIDE_HEADLINE_RE = re.compile(
    r"\b(?:"
    + "|".join(
        (*_EXPLICIT_VIEWER_PATTERNS, *_WATCH_GUIDE_EXTRA_PATTERNS, *_WATCH_GUIDE_HEADLINE_ONLY_PATTERNS)
    )
    + r")\b"
)
_WATCH_GUIDE_BODY_PATTERN_RE = re.compile(
    r"\b(?:" + "|".join((*_EXPLICIT_VIEWER_PATTERNS, *_WATCH_GUIDE_EXTRA_PATTERNS)) + r")\b"
)

_LIVE_STREAM_CONTEXT_RE = re.compile(
    r"\blive\s+stream(?:ing)?\b|\blivestream\b"
)
_LIVE_STREAM_GUIDE_CUE_RE = re.compile(
    r"\b(?:watch|tv|channel|free|online|guide|today|tonight|this\s+weekend|coverage|start\s+time|schedule)\b"
)

_WATCH_GUIDE_BODY_CLAUSE_RE = re.compile(
    r"\b(?:"
    r"(?:fans|viewers|subscribers)\b.{0,30}\bcan\s+(?:watch|stream)\b.{0,40}\b(?:live\s+(?:on|via)|on\s+tv|streaming)|"
    r"watch\s+(?:the\s+)?(?:race|qualifying|sprint|session|test|gala|ceremony|action|grand\s+prix|gp)\s+live\s+(?:on|via)|"
    r"(?:will\s+be|is)\s+(?:broadcast|televised|aired|shown|streamed)\s+(?:live\s+)?(?:on|via)|"
    r"tune\s+in\s+(?:on|to|at)|"
    r"(?:live\s+)?stream(?:ing)?\s+(?:is\s+)?available\s+(?:on|via)|"
    r"(?:saksikan|tonton|menyaksikannya)\b.{0,40}\b(?:siaran\s+langsung|live\s+streaming)|"
    r"siaran\s+langsung\s+(?:di|melalui|via)|"
    r"(?:retransmision|transmision)\s+en\s+(?:vivo|directo)\b.{0,40}\b(?:disponible\s+en|en|por)|"
    r"se\s+podra\s+ver\s+(?:en|por)"
    r")\b"
)

_GOVERNANCE_VOTE_RE = re.compile(
    r"\b(?:"
    r"(?:fia|f1\s+commission|world\s+motor\s+sport\s+council|wmsc|senate|stewards|"
    r"teams|constructors|manufacturers|shareholders|board|committee|gpda|drivers)"
    r"\s+(?:have\s+|has\s+|unanimously\s+)?(?:to\s+)?vot(?:e|ed|ing)|"
    r"vot(?:e|ed|ing)\s+(?:unanimously\s+)?"
    r"(?:to\s+(?:approve|ratify|reject|ban|introduce|adopt|change|keep|scrap|delay|amend)|"
    r"in\s+favou?r|against|on\s+(?:the\s+)?(?:rules|regulations|format|calendar|proposal|budget\s+cap|penalties|sprint))|"
    r"(?:governance|regulation|rules|technical|commission|council)\s+vote"
    r")\b"
)

_POLL_OWNERSHIP_WORDS = r"(?:poll|polling|encuesta|sondeo|sondage|sondaggio|umfrage)"
_SHARED_THIRD_PARTY_PUBLISHERS = (
    r"autosport|motorsport(?:\.com)?|crash(?:\.net)?|gpfans|planetf1|racefans|"
    r"racingnews365(?:\.com)?|gpblog(?:\.com)?|speedweek|marca|motorsport-total|"
    r"f1i(?:\.com)?|pitpass|total-motorsport|motorsportweek|grandprix247"
)
_THIRD_PARTY_PUBLISHER_PREFIX_NAMES = (
    _SHARED_THIRD_PARTY_PUBLISHERS + r"|the-race|the\s+race(?='s\b)"
)
_THIRD_PARTY_PUBLISHER_BY_NAMES = (
    _SHARED_THIRD_PARTY_PUBLISHERS
    + r"|the[\s-]+race|"
    r"(?!(?:[a-z0-9-]+\.)*(?:formula1|motogp|fia|fim-moto)\.com\b)"
    r"(?:[a-z0-9-]+\.)+(?:com|net|org|io|co\.uk|nl|es|it|fr|de|id|uk)"
)

_THIRD_PARTY_POLL_OWNERSHIP_RE = re.compile(
    r"\b(?:"
    r"(?:our|readers?'?|audience|weekly|daily)\s+(?:[a-z0-9'-]+\s+){0,4}?"
    + _POLL_OWNERSHIP_WORDS
    + r"|"
    r"(?:vote|voting|cast\s+your\s+vote|have\s+your\s+say|take\s+part)\s+(?:now\s+)?in\s+our|"
    r"(?:"
    + _THIRD_PARTY_PUBLISHER_PREFIX_NAMES
    + r")(?:'s)?\s+(?:[a-z0-9'-]+\s+){0,4}?"
    + _POLL_OWNERSHIP_WORDS
    + r"|"
    + _POLL_OWNERSHIP_WORDS
    + r"(?:\s+(?:conducted|run|hosted|launched|carried\s+out))?"
    r"\s+(?:by|from)\s+(?:the\s+)?(?:"
    + _THIRD_PARTY_PUBLISHER_BY_NAMES
    + r")|"
    r"nuestra\s+encuesta|nuestro\s+sondeo|"
    r"polling\s+kami|jajak\s+pendapat\s+kami|"
    r"notre\s+sondage|il\s+nostro\s+sondaggio|unsere\s+umfrage"
    r")\b"
)

_NAMED_OFFICIAL_AWARD_RE = re.compile(
    r"\b(?:driver\s+of\s+the\s+day|rider\s+of\s+the\s+race)\b"
)

_OFFICIAL_HOST_SUB = r"(?:https?://)?(?:[a-z0-9-]+\.)*(?:formula1|motogp)\.com(?![a-z0-9.-])"
_OFFICIAL_DOMAIN_VOTE_ATTRIBUTION_RE = re.compile(
    r"(?:"
    r"\b(?:vote|voting|cast\s+(?:your\s+)?vote|submit\s+(?:your\s+|their\s+)?(?:vote|choice|pick)s?|"
    r"have\s+your\s+say|take\s+part)\b[^.!?\n]{0,45}\b(?:on|at|via)\s+" + _OFFICIAL_HOST_SUB + r"|"
    r"\b(?:official\s+)?(?:f1|formula\s*1|motogp)\s+(?:fan\s+)?(?:vote|voting|poll)\b[^.!?\n]{0,45}\b(?:on|at|via)\s+"
    + _OFFICIAL_HOST_SUB
    + r"|"
    r"\b(?:voting|fan\s+vote|poll)\s+(?:is\s+)?(?:open|live|available|hosted|held|conducted)\s+(?:on|at|via)\s+"
    + _OFFICIAL_HOST_SUB
    + r"|"
    r"(?<![a-z0-9.-])(?:[a-z0-9-]+\.)*(?:formula1|motogp)\.com(?:'s)?\s+(?:official\s+)?(?:fan\s+)?(?:vote|voting|poll)\b"
    r")"
)

_OFFICIAL_ORGANIZER_ATTRIBUTION_RE = re.compile(
    r"\b(?:"
    r"official\s+(?:f1|formula\s*1|motogp)\s+(?:fan\s+)?(?:vote|voting|poll)|"
    r"(?:f1|formula\s*1|motogp)(?:'s)?\s+official\s+(?:fan\s+)?(?:vote|voting|poll)|"
    r"(?:organized|organised|run|hosted|launched|opened)\s+by\s+(?:f1|formula\s*1|motogp)|"
    r"(?:official\s+(?:f1|formula\s*1|motogp)\s+app|(?:f1|formula\s*1|motogp)\s+official\s+(?:app|website))|"
    r"(?:voting|pemungutan\s+suara)\s+resmi\s+(?:f1|formula\s*1|motogp)|"
    r"(?:votacion|encuesta)\s+oficial\s+(?:de\s+|del\s+)?(?:f1|formula\s*1|motogp)"
    r")\b"
)

_FAN_POLL_HEADLINE_RE = re.compile(
    r"(?:^\s*(?:poll|polling|encuesta|sondeo|sondage|sondaggio|umfrage)\s*[:\-])|"
    r"\b(?:"
    r"(?:fan|reader|readers'?|audience|weekly|daily|live|post-race|pre-race)\s+poll|"
    r"poll\s*:\s*|"
    r"poll\s+results|"
    r"results\s+of\s+(?:our|the)\s+poll|"
    r"have\s+your\s+say|cast\s+your\s+vote|"
    r"vote\s+(?:now|below|in\s+our)|"
    r"(?:readers|fans)\s+voted\s+in\s+(?:our|the)\s+(?:poll|survey)|"
    r"jajak\s+pendapat|polling\s+(?:pembaca|penggemar)|hasil\s+(?:polling|jajak\s+pendapat)|"
    r"ikuti\s+polling|vote\s+sekarang|berikan\s+suara\s+anda|"
    r"encuesta\s+de\s+los\s+lectores|resultados?\s+de\s+la\s+encuesta|"
    r"vota\s+(?:ahora|en\s+nuestra)|deja\s+tu\s+voto|"
    r"resultats?\s+du\s+sondage|votez\s+maintenant|"
    r"risultati\s+del\s+sondaggio|vota\s+(?:ora|nel\s+nostro)|"
    r"umfrageergebnis(?:se)?|stimmt\s+(?:jetzt\s+)?ab"
    r")\b"
)

_PCT = r"\d{1,3}(?:\.\d+)?(?:\s*%|\s+per\s*cent\b)"

_FAN_POLL_BODY_CLAUSE_RE = re.compile(
    r"\b(?:"
    r"vot(?:e|ing)\s+(?:now\s+|below\s+)?in\s+(?:our|the)(?:\s+(?:latest|recent|new|weekly|daily|subsequent))?\s+poll|"
    r"take\s+part\s+in\s+(?:our|the)\s+(?:poll|survey|encuesta|sondage|sondaggio|umfrage)|"
    r"let\s+us\s+know\s+(?:what\s+you\s+think\s+)?(?:by\s+voting|in\s+(?:our|the(?:\s+latest)?)\s+poll)|"
    r"(?:readers|fans)\s+(?:who\s+)?voted\s+in\s+(?:our|the|a(?:\s+(?:subsequent|recent|follow-up|previous))?)\s+poll|"
    r"click\s+to\s+vote|"
    r"select\s+your\s+(?:pick|choice)\s+below|"
    r"(?:according\s+to|in)\s+our\s+(?:recent\s+)?(?:poll|survey)|"
    r"(?:our|the)\s+poll\s+showed|"
    + _PCT
    + r"\s+of\s+(?:fans|readers|voters|respondents)\s+(?:voted|backed|picked|chose|believe|believed|said|agreed)|"
    r"(?:won|topped)\s+(?:our|the)\s+poll\s+with\s+"
    + _PCT
    + r"|"
    r"(?:our|the|a)\s+(?:[a-z0-9'-]+\s+){0,2}?poll\s+"
    r"(?:clos(?:ed|ing)|finish(?:ed|ing)|end(?:ed|ing)|stood|stands)\s+(?:at|with)\s+"
    + _PCT
    + r"|"
    r"sebanyak\s+"
    + _PCT
    + r"\s+(?:pembaca|penggemar)\s+memilih|"
    r"(?:el\s+)?"
    + _PCT
    + r"\s+de\s+los\s+(?:votos|encuestados|lectores)"
    r")(?=\W|$)"
)

_POLL_TALLY_PERCENT_RE = re.compile(
    r"\b(?:received|took|got)\s+" + _PCT + r"\s+of\s+the\s+votes?\b"
    r"|\bof\s+(?:the\s+)?(?:respondents|voters|readers|fans)\s*[,:]?\s+" + _PCT + r"(?=\W|$)"
)
_POLL_WORD_RE = re.compile(
    r"\b(?:poll|polling|survey|encuesta|sondeo|sondage|sondaggio|umfrage)\b"
)


def _normalize_text(text: str | None) -> str:
    """Strip combining marks, normalize quotes/dashes, and casefold."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    no_marks = "".join(c for c in decomposed if not unicodedata.combining(c))
    return no_marks.translate(_QUOTE_TRANSLATION).casefold()


def _parse_url_info(url: str | None) -> tuple[str, str]:
    """Safely extract normalized hostname and last path slug, ignoring query/fragment."""
    if not url or not isinstance(url, str):
        return "", ""
    raw = url.strip()
    if not raw:
        return "", ""
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").casefold()
        host = (parsed.hostname or "").strip(".").casefold() if scheme in {"http", "https"} else ""
        path = unquote(parsed.path or "")
    except Exception:
        return "", ""

    segments = [seg for seg in path.split("/") if seg]
    if not segments:
        return host, ""

    last_seg = segments[-1]
    last_seg = re.sub(r"\.(?:html?|php|amp|aspx)$", "", last_seg, flags=re.IGNORECASE)
    slug_text = re.sub(r"[-_+]+", " ", _normalize_text(last_seg)).strip()
    return host, slug_text


def _is_official_series_host(host: str) -> bool:
    """Return True only for formula1.com / motogp.com and their subdomains."""
    if not host:
        return False
    return (
        host == "formula1.com"
        or host.endswith(".formula1.com")
        or host == "motogp.com"
        or host.endswith(".motogp.com")
    )


def _strip_cross_link_sentences(text: str) -> str:
    """Drop cross-link CTA sentences while keeping neighboring substantive instructions."""
    kept = [
        sentence
        for sentence in re.split(r"(?<=[.!?])\s+", text)
        if sentence and not _CROSS_LINK_CTA_RE.search(sentence)
    ]
    return " ".join(kept)


def _clean_content_paragraphs(content: str | None) -> list[str]:
    """Extract meaningful normalized paragraphs, excluding teasers, giveaways, quotes, and cross-links."""
    if not content:
        return []
    paragraphs: list[str] = []
    for raw_block in re.split(r"\r?\n+", content):
        if raw_block.lstrip().startswith(">"):
            continue
        norm = _normalize_text(raw_block).strip()
        if not norm:
            continue
        if _TEASER_OR_SOURCE_LINE_RE.match(norm):
            continue
        if _FOOTER_GIVEAWAY_RE.search(norm):
            continue
        if _UNRELATED_VIDEO_LINE_RE.match(norm):
            continue
        if _BARE_URL_OR_MD_LINK_LINE_RE.match(norm):
            continue
        if _VIDEO_URL_RE.search(norm) and not _EXPLICIT_VIEWER_GUIDE_RE.search(norm):
            continue

        stripped = _INLINE_QUOTED_SPAN_RE.sub(" ", norm)
        stripped = _INLINE_SOURCE_PAREN_RE.sub(" ", stripped)
        stripped = " ".join(stripped.split())
        stripped = _strip_cross_link_sentences(stripped)
        if stripped:
            paragraphs.append(stripped)
    return paragraphs


def _has_watch_guide_signal(
    text: str,
    *,
    include_headline_only: bool,
    include_body_clauses: bool,
) -> bool:
    """Return True when text contains clear watch/broadcast guide signals."""
    if not text:
        return False
    if _RIGHTS_OR_STREAM_NEWS_RE.search(text) and not _EXPLICIT_VIEWER_GUIDE_RE.search(text):
        return False
    headline_re = _WATCH_GUIDE_HEADLINE_RE if include_headline_only else _WATCH_GUIDE_BODY_PATTERN_RE
    if headline_re.search(text):
        return True
    if (
        _LIVE_STREAM_CONTEXT_RE.search(text)
        and _LIVE_STREAM_GUIDE_CUE_RE.search(text)
        and not _RIGHTS_OR_STREAM_NEWS_RE.search(text)
    ):
        return True
    if include_body_clauses and _WATCH_GUIDE_BODY_CLAUSE_RE.search(text):
        return True
    return False


def _has_fan_poll_signal(text: str, *, include_body_clauses: bool) -> bool:
    """Return True when text contains editorial poll, voting instruction, or tally signals."""
    if not text:
        return False
    if _GOVERNANCE_VOTE_RE.search(text) and not _THIRD_PARTY_POLL_OWNERSHIP_RE.search(text):
        return False
    if _THIRD_PARTY_POLL_OWNERSHIP_RE.search(text):
        return True
    if _FAN_POLL_HEADLINE_RE.search(text):
        return True
    if include_body_clauses:
        if _FAN_POLL_BODY_CLAUSE_RE.search(text):
            return True
        if _POLL_TALLY_PERCENT_RE.search(text) and _POLL_WORD_RE.search(text):
            return True
    return False


def _has_official_vote_attribution(title_norm: str, body_paragraphs: list[str], host: str) -> bool:
    """Return True when voting is an official F1 or MotoGP vote not owned by a third party."""
    if _is_official_series_host(host):
        return True

    combined = " ".join(part for part in [title_norm, *body_paragraphs] if part)
    if not combined:
        return False

    # Publisher-owned polls stay excluded even if they borrow an official award name.
    if _THIRD_PARTY_POLL_OWNERSHIP_RE.search(combined):
        return False

    if _NAMED_OFFICIAL_AWARD_RE.search(combined):
        return True
    if _OFFICIAL_ORGANIZER_ATTRIBUTION_RE.search(combined):
        return True
    if _OFFICIAL_DOMAIN_VOTE_ATTRIBUTION_RE.search(combined) and "not an official" not in combined:
        return True
    return False


def mode2_article_skip_reason(
    title: str | None,
    content: str | None,
    url: str | None = None,
) -> str | None:
    """Classify a Mode 2 article as 'watch_guide', 'fan_poll', or None (eligible).

    Watch guides are evaluated before any official F1/MotoGP voting exceptions.
    """
    title_norm = " ".join(_normalize_text(title).split())
    host, slug_norm = _parse_url_info(url)
    body_paragraphs = _clean_content_paragraphs(content)

    # 1. Watch guides take precedence over poll exceptions.
    if _has_watch_guide_signal(title_norm, include_headline_only=True, include_body_clauses=False):
        return WATCH_GUIDE
    if _has_watch_guide_signal(slug_norm, include_headline_only=True, include_body_clauses=False):
        return WATCH_GUIDE

    title_is_rights_news = bool(
        _RIGHTS_OR_STREAM_NEWS_RE.search(title_norm)
        and not _EXPLICIT_VIEWER_GUIDE_RE.search(title_norm)
    )
    for paragraph in body_paragraphs:
        if _has_watch_guide_signal(
            paragraph,
            include_headline_only=False,
            include_body_clauses=not title_is_rights_news,
        ):
            return WATCH_GUIDE

    # 2. Fan polls (publisher-operated), unless preserved as an official F1/MotoGP vote.
    is_poll = (
        _has_fan_poll_signal(title_norm, include_body_clauses=False)
        or _has_fan_poll_signal(slug_norm, include_body_clauses=False)
        or any(_has_fan_poll_signal(p, include_body_clauses=True) for p in body_paragraphs)
    )
    if is_poll and not _has_official_vote_attribution(title_norm, body_paragraphs, host):
        return FAN_POLL

    return None
