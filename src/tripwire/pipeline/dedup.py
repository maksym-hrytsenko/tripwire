"""Deduplication: exact (same canonical URL / id) and same-event clustering across sources.

Same-event detection compares title token sets inside a sliding time window. It is cheap,
needs no model and catches the common case of one headline rewritten by several outlets.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from ..models import NewsItem


class DedupKind(str, Enum):
    NEW = "new"
    EXACT = "exact"
    SAME_EVENT = "same_event"


@dataclass
class _Entry:
    item_id: str
    cluster_id: str
    source_id: str
    tokens: frozenset[str]
    seen_at: datetime
    text: frozenset[str] = frozenset()  # title + the start of the summary


@dataclass
class DedupResult:
    kind: DedupKind
    cluster_id: str
    cluster_sources: set[str] = field(default_factory=set)
    similarity: float = 0.0


def similarity(a: frozenset[str], b: frozenset[str]) -> float:
    """Overlap coefficient with a Jaccard floor; robust to one title being a longer rewrite."""
    if not a or not b:
        return 0.0
    common = len(a & b)
    if common < 3:
        return 0.0
    overlap = common / min(len(a), len(b))
    jaccard = common / len(a | b)
    return max(jaccard, overlap * 0.85)


GRAY_ZONE = 0.3  # titles this similar (but below the threshold) are compared with the start of the text too
TEXT_CHARS = 400


def _text_tokens(item: NewsItem) -> frozenset[str]:
    from .normalize import title_tokens

    return title_tokens(f"{item.title} {item.summary[:TEXT_CHARS]}") if item.summary else item.tokens


class Deduplicator:
    def __init__(self, window: timedelta = timedelta(hours=12), threshold: float = 0.55, max_entries: int = 20000):
        self.window = window
        self.threshold = threshold
        self._entries: deque[_Entry] = deque(maxlen=max_entries)
        self._ids: dict[str, str] = {}  # item id -> cluster id

    def __len__(self) -> int:
        return len(self._entries)

    def remember(self, item_id: str, cluster_id: str, source_id: str, tokens: frozenset[str], seen_at: datetime,
                 text: frozenset[str] = frozenset()) -> None:
        self._entries.append(_Entry(item_id, cluster_id, source_id, tokens, seen_at, text or tokens))
        self._ids[item_id] = cluster_id

    def _expire(self, now: datetime) -> None:
        cutoff = now - self.window
        while self._entries and self._entries[0].seen_at < cutoff:
            old = self._entries.popleft()
            if self._ids.get(old.item_id) == old.cluster_id:
                self._ids.pop(old.item_id, None)

    def check(self, item: NewsItem) -> DedupResult:
        """Classify an item and register it. Exact duplicates are not registered again."""
        self._expire(item.fetched_at)
        if item.id in self._ids:
            return DedupResult(DedupKind.EXACT, self._ids[item.id])

        best: _Entry | None = None
        best_score = 0.0
        text = _text_tokens(item)
        for entry in reversed(self._entries):
            score = similarity(item.tokens, entry.tokens)
            if GRAY_ZONE <= score < self.threshold and len(text) > len(item.tokens) and len(entry.text) > len(entry.tokens):
                # a rewrite with another headline: the first sentences tell the same story (both have a text)
                score = max(score, similarity(text, entry.text) * 0.95)
            if score > best_score:
                best, best_score = entry, score

        if best is not None and best_score >= self.threshold:
            cluster_id = best.cluster_id
            self.remember(item.id, cluster_id, item.source_id, item.tokens, item.fetched_at, text)
            sources = {e.source_id for e in self._entries if e.cluster_id == cluster_id}
            return DedupResult(DedupKind.SAME_EVENT, cluster_id, sources, best_score)

        self.remember(item.id, item.id, item.source_id, item.tokens, item.fetched_at, text)
        return DedupResult(DedupKind.NEW, item.id, {item.source_id})
