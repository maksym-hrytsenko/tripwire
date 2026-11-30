"""Finds which of your holdings (or the companies inside your ETFs) a news item is about."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from ..models import NewsItem
from .events import ESCALATE_BONUS, EventKind, classify
from .models import Holding, Portfolio

_SUFFIXES = re.compile(
    r"\b(incorporated|inc|corporation|corp|company|co|plc|ltd|limited|ag|se|nv|n\.v|sa|s\.a|spa|asa|ab|oyj|holdings?|"
    r"group|class [a-c]|cl [a-c]|com|the|adr|reg|registered|shs|ord)\b\.?",
    re.IGNORECASE,
)
_COMMON_FIRST_WORDS = frozenset(
    "american general united first national international bank global china taiwan japan canadian royal "
    "new north south east west central federal standard capital financial energy health pacific euro".split()
)
EXCHANGES = r"(?:NASDAQ|Nasdaq|NYSE|NYSE American|AMEX|LSE|XETRA|Xetra|OTC|TSX|Euronext)"


@dataclass(frozen=True)
class Exposure:
    ticker: str
    name: str
    via: str = ""  # ETF ticker when the company is held through a fund
    fund_weight: float | None = None  # % of that fund
    portfolio_share: float | None = None  # % of your portfolio, when weights are known
    symbol: str = ""  # price symbol for measuring the reaction


@dataclass
class PortfolioMatch:
    kind: EventKind
    escalated: bool
    exposures: list[Exposure] = field(default_factory=list)

    @property
    def tickers(self) -> list[str]:
        return list(dict.fromkeys(e.ticker for e in self.exposures))

    @property
    def total_share(self) -> float | None:
        shares = [e.portfolio_share for e in self.exposures if e.portfolio_share is not None]
        return sum(shares) if shares else None

    @property
    def direct(self) -> bool:
        return any(not e.via for e in self.exposures)

    def score(self, general_score: int) -> int:
        """Portfolio score 0..100:

            0.5 × general score + event kind (full for a direct holding, half through an ETF)
            + 15 for strong wording + 10 for a direct holding + exposure (share / 2, at most 10)
        """
        kind = self.kind.score if self.direct else self.kind.score / 2
        bonus = (ESCALATE_BONUS if self.escalated else 0) + (10 if self.direct else 0)
        if self.total_share:
            bonus += min(10, self.total_share / 2)
        return int(max(0, min(100, round(0.5 * general_score + kind + bonus))))

    @property
    def event_type(self) -> str:
        return f"portfolio:{self.kind.id}"


def clean_company_name(name: str) -> str:
    text = re.sub(r"[,&]", " ", name)
    text = _SUFFIXES.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" .-")


def name_variants(name: str, aliases: list[str] | None = None) -> list[str]:
    variants: list[str] = []
    cleaned = clean_company_name(name)
    if len(cleaned) >= 3:
        variants.append(cleaned)
        first = cleaned.split()[0]
        if " " in cleaned and len(first) >= 4 and first.lower() not in _COMMON_FIRST_WORDS:
            variants.append(first)
    variants.extend(a for a in aliases or [] if a.strip())
    return list(dict.fromkeys(variants))


def _name_pattern(variant: str) -> re.Pattern[str]:
    body = r"\s+".join(re.escape(w) for w in variant.split())
    if len(variant) >= 6:
        return re.compile(rf"(?<![\w]){body}(?![\w])", re.IGNORECASE)
    # Short names ("Meta", "Apple") only in their capitalised form, to avoid "apple pie".
    titled = r"\s+".join(re.escape(w[:1].upper() + w[1:].lower()) for w in variant.split())
    upper = r"\s+".join(re.escape(w.upper()) for w in variant.split())
    return re.compile(rf"(?<![\w])(?:{titled}|{upper})(?![\w])")


def _ticker_pattern(ticker: str) -> re.Pattern[str]:
    base = re.escape(ticker.split(".")[0])
    return re.compile(rf"(?:\${base}(?![\w])|\({EXCHANGES}?:?\s*{base}\)|{EXCHANGES}:\s*{base}(?![\w]))")


@dataclass
class _Target:
    exposure: Exposure
    patterns: list[re.Pattern[str]]


class PortfolioMatcher:
    def __init__(self, portfolio: Callable[[], Portfolio], *, top_constituents: int = 25):
        self._portfolio = portfolio
        self.top_constituents = top_constituents
        self._cache_key: str | None = None
        self._targets: list[_Target] = []

    def _build(self, portfolio: Portfolio) -> list[_Target]:
        targets: list[_Target] = []
        for h in portfolio.holdings:
            targets.append(_Target(
                Exposure(h.ticker, h.name or h.ticker, portfolio_share=h.weight, symbol=h.symbol),
                [_ticker_pattern(h.ticker), *(_name_pattern(v) for v in name_variants(h.name, h.aliases))],
            ))
            if h.kind == "etf":
                targets.extend(self._constituent_targets(h))
        return targets

    def _constituent_targets(self, fund: Holding) -> list[_Target]:
        out = []
        top = sorted(fund.constituents, key=lambda c: -c.weight)[: self.top_constituents]
        for c in top:
            share = fund.weight * c.weight / 100 if fund.weight is not None else None
            out.append(_Target(
                Exposure(c.ticker, c.name or c.ticker, via=fund.ticker, fund_weight=c.weight, portfolio_share=share,
                         symbol=c.ticker),
                [_ticker_pattern(c.ticker), *(_name_pattern(v) for v in name_variants(c.name))],
            ))
        return out

    def targets(self) -> list[_Target]:
        portfolio = self._portfolio()
        key = repr(portfolio.to_list())
        if key != self._cache_key:
            self._targets = self._build(portfolio)
            self._cache_key = key
        return self._targets

    def match(self, item: NewsItem) -> PortfolioMatch | None:
        targets = self.targets()
        if not targets:
            return None
        tagged = {t.upper() for t in item.tickers}
        text = item.text
        exposures = [
            t.exposure for t in targets
            if t.exposure.ticker in tagged or any(p.search(text) for p in t.patterns)
        ]
        if not exposures:
            return None
        kind, escalated = classify(text, item.event_hint)
        return PortfolioMatch(kind, escalated, list(dict.fromkeys(exposures)))
