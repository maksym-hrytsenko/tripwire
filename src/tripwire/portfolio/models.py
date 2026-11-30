"""Portfolio holdings and ETF constituents (stored encrypted, see private/store.py)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

KINDS = ("stock", "etf")
_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,14}$")
HOLDINGS_FORMATS = ("csv", "ishares")


def clean_ticker(value: str) -> str:
    ticker = value.strip().upper().lstrip("$")
    if not _TICKER_RE.match(ticker):
        raise ValueError(f"bad ticker: {value!r}")
    return ticker


@dataclass
class Constituent:
    ticker: str
    name: str
    weight: float  # percent of the fund

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Constituent":
        return cls(ticker=str(data.get("ticker", "")).upper(), name=str(data.get("name", "")),
                   weight=float(data.get("weight", 0.0)))


@dataclass
class Holding:
    ticker: str
    kind: str = "stock"  # stock | etf
    weight: float | None = None  # percent of the portfolio, optional
    name: str = ""
    aliases: list[str] = field(default_factory=list)  # extra names to look for in news
    price_symbol: str = ""  # Yahoo symbol when it differs from the ticker (VWCE.DE)
    cik: str = ""  # SEC Central Index Key; looked up from the ticker when empty
    ir_rss: str = ""  # investor-relations RSS feed, if the company has one
    holdings_url: str = ""  # ETF: issuer's CSV of holdings
    constituents: list[Constituent] = field(default_factory=list)  # ETF: top positions
    constituents_updated: str = ""

    def validate(self) -> None:
        self.ticker = clean_ticker(self.ticker)
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if self.weight is not None and not 0 < self.weight <= 100:
            raise ValueError("weight must be within 0..100 %")

    @property
    def symbol(self) -> str:
        return self.price_symbol or self.ticker

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Holding":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "constituents"}
        holding = cls(**known)
        holding.constituents = [Constituent.from_dict(c) for c in data.get("constituents", [])]
        if holding.weight is not None:
            holding.weight = float(holding.weight)
        holding.aliases = list(holding.aliases)
        holding.validate()
        return holding


@dataclass
class Portfolio:
    holdings: list[Holding] = field(default_factory=list)

    def get(self, ticker: str) -> Holding | None:
        ticker = ticker.upper()
        return next((h for h in self.holdings if h.ticker == ticker), None)

    def to_list(self) -> list[dict[str, Any]]:
        return [h.to_dict() for h in self.holdings]

    @classmethod
    def from_list(cls, rows: list[dict[str, Any]] | None) -> "Portfolio":
        return cls([Holding.from_dict(r) for r in rows or []])

    @classmethod
    def from_file(cls, path: Path) -> "Portfolio":
        """Read config/portfolio.toml: [[holding]] blocks (see config/portfolio.example.toml)."""
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
        rows = []
        for entry in raw.get("holding", []):
            entry = dict(entry)
            entry["constituents"] = [
                {"ticker": c[0], "name": c[1], "weight": c[2]} if isinstance(c, list) else c
                for c in entry.get("constituents", [])
            ]
            rows.append(entry)
        return cls.from_list(rows)
