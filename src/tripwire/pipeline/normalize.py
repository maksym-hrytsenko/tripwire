"""Normalization: clean text, canonical URL, stable id and token set for deduplication."""

from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..models import NewsItem, RawItem

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[a-z0-9]+(?:[.%][0-9]+)?%?")
_TRACKING_PREFIXES = ("utm_", "mc_", "fbclid", "gclid", "cmpid", "ref", "src", "__source", "mod")

STOPWORDS = frozenset(
    """
    a an the and or but of to in on at by for from with as is are was were be been being it its this that
    these those after before over under into than then new says said say will would could may might has have
    had not no yes more most less up down out about amid against per via s us u.s report reports update live
    breaking urgent just exclusive
    """.split()
)

MAX_SUMMARY = 1200

# Common aliases so rewrites of one headline produce the same tokens.
ALIASES = (
    (re.compile(r"\beuropean union\b"), "eu"),
    (re.compile(r"\b(united states|u\.s\.a?\.?)(?=\W|$)"), "usa"),
    (re.compile(r"\b(united kingdom|u\.k\.)(?=\W|$)"), "uk"),
    (re.compile(r"\bfederal reserve\b"), "fed"),
    (re.compile(r"\bper ?cent\b"), "%"),
)
KEEP_SHORT = frozenset({"eu", "uk", "un", "ai", "fx"})


def clean_text(value: str) -> str:
    text = _TAG_RE.sub(" ", value or "")
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES)
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower(), path, urlencode(query), ""))


def _stem(word: str) -> str:
    """Deliberately crude suffix stripping: imposes/imposed/imposing -> impos."""
    if any(c.isdigit() for c in word):
        return word
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 4 and word.endswith("ed"):
        word = word[:-2]
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]
    return word


def title_tokens(title: str) -> frozenset[str]:
    text = title.lower()
    for pattern, replacement in ALIASES:
        text = pattern.sub(replacement, text)
    words = _WORD_RE.findall(text)
    return frozenset(
        _stem(w)
        for w in words
        if w not in STOPWORDS and (len(w) > 2 or w in KEEP_SHORT or any(c.isdigit() for c in w))
    )


def item_id(source_id: str, url: str, external_id: str | None) -> str:
    basis = canonical_url(url) if url else f"{source_id}:{external_id}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]


def normalize(raw: RawItem, now: datetime | None = None) -> NewsItem:
    now = now or datetime.now(timezone.utc)
    title = clean_text(raw.title)
    summary = clean_text(raw.summary)
    if summary.lower().startswith(title.lower()):
        summary = summary[len(title) :].lstrip(" .:-—")
    if len(summary) > MAX_SUMMARY:
        summary = summary[: MAX_SUMMARY - 1].rstrip() + "…"
    published = raw.published_at or now
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    if published > now:  # some feeds put future timestamps
        published = now
    url = canonical_url(raw.url) if raw.url else ""
    return NewsItem(
        id=item_id(raw.source_id, raw.url, raw.external_id),
        source_id=raw.source_id,
        source_name=raw.source_name,
        title=title,
        summary=summary,
        url=url or raw.url,
        published_at=published,
        fetched_at=now,
        official=raw.official,
        weight=raw.weight,
        tokens=title_tokens(title),
        tickers=tuple(t.upper() for t in raw.tickers),
        event_hint=raw.event_hint,
    )
