"""Core data types shared by every stage of the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import Any


class Severity(IntEnum):
    """How loudly an item should reach the user."""

    IGNORE = 0
    INFO = 1  # stored, never pushed
    IMPORTANT = 2  # pushed silently
    URGENT = 3  # pushed with sound

    @classmethod
    def parse(cls, value: str) -> "Severity":
        return cls[value.strip().upper()]

    @property
    def key(self) -> str:
        return self.name.lower()


@dataclass(frozen=True)
class RawItem:
    """An item exactly as a source produced it (before normalization)."""

    source_id: str
    source_name: str
    title: str
    url: str
    summary: str = ""
    published_at: datetime | None = None
    external_id: str | None = None
    official: bool = False
    weight: float = 1.0
    tickers: tuple[str, ...] = ()  # companies the source says the item is about (portfolio feeds)
    event_hint: str = ""  # event kind from structured data, e.g. an SEC form type


@dataclass
class NewsItem:
    """A normalized item: clean text, canonical URL, stable id, dedup tokens."""

    id: str
    source_id: str
    source_name: str
    title: str
    summary: str
    url: str
    published_at: datetime
    fetched_at: datetime
    official: bool
    weight: float
    tokens: frozenset[str] = field(default_factory=frozenset)
    tickers: tuple[str, ...] = ()
    event_hint: str = ""

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.summary}".strip()


@dataclass
class Affects:
    """Who and what an event touches."""

    markets: list[str] = field(default_factory=list)
    currencies: list[str] = field(default_factory=list)
    sectors: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.markets or self.currencies or self.sectors or self.assets)

    def merge(self, other: "Affects") -> "Affects":
        def union(a: list[str], b: list[str]) -> list[str]:
            return list(dict.fromkeys([*a, *b]))

        return Affects(
            markets=union(self.markets, other.markets),
            currencies=union(self.currencies, other.currencies),
            sectors=union(self.sectors, other.sectors),
            assets=union(self.assets, other.assets),
        )

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "markets": self.markets,
            "currencies": self.currencies,
            "sectors": self.sectors,
            "assets": self.assets,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "Affects":
        data = data or {}
        return cls(
            markets=list(data.get("markets", [])),
            currencies=list(data.get("currencies", [])),
            sectors=list(data.get("sectors", [])),
            assets=list(data.get("assets", [])),
        )


@dataclass
class RuleResult:
    """Output of the cheap rule-based stage."""

    score: int
    topics: list[str]
    matched: list[str]
    profile_hits: list[str]
    affects: Affects
    reasons: list[str] = field(default_factory=list)


@dataclass
class AiResult:
    """Output of the optional model-based stage."""

    importance: int
    severity: str
    headline: str
    summary: str
    topics: list[str]
    affects: Affects
    profile_impact: str
    cost_usd: float = 0.0
    cached: bool = False


@dataclass
class Alert:
    """A scored item ready for delivery."""

    item: NewsItem
    score: int
    severity: Severity
    topics: list[str]
    headline: str
    summary: str
    affects: Affects
    profile_impact: str = ""
    extra_sources: int = 0
    ai_used: bool = False
    original_language: bool = True  # True when headline/summary are the source's own text
    event_type: str = ""  # primary rule topic (or "portfolio:<kind>"), used by the market feedback loop
    history: Any = None  # market.stats.HistoryHint: how similar events moved markets before
    portfolio: Any = None  # portfolio.matcher.PortfolioMatch when the item touches your holdings
    channel: str = "general"  # market | portfolio: what made it urgent (portfolio has its own quiet hours)
    why: str = ""  # the explicit reason an item is urgent, shown in the message
    assets: list[str] = field(default_factory=list)  # watched assets an urgent market event can move
    label: str = ""  # the urgent event type, shown in the header
    direction: dict[str, str] = field(default_factory=dict)  # asset -> up | down | unclear (from the model)
    impact: str = ""  # high | medium | low (from the model)
    merge_into: Any = None  # pipeline.gate record: append to that earlier message instead of a new one
    refutes: Any = None  # pipeline.gate record: a denial of that earlier push, sent as a reply to it
