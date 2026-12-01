"""Builds position charts and regular summaries from the stored lots, targets and daily prices."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Awaitable, Callable

from ..portfolio.positions import positions
from ..private import PrivateStore
from ..tax import czech
from .render import ChartData, render

log = logging.getLogger(__name__)

RANGES = {"3m": "3mo", "6m": "6mo", "1y": "1y", "2y": "2y", "5y": "5y", "max": "max"}
PriceFetch = Callable[[str, str], Awaitable[tuple[list[tuple[date, float]], str]]]


def tradingview_url(ticker: str, symbol: str) -> str:
    """Opens the instrument on tradingview.com (a plain link; no TradingView data is used here)."""
    if symbol.endswith(".L"):
        return f"https://www.tradingview.com/chart/?symbol=LSE:{ticker}"
    if symbol.endswith(".DE"):
        return f"https://www.tradingview.com/chart/?symbol=XETR:{ticker}"
    return f"https://www.tradingview.com/chart/?symbol={ticker}"


@dataclass
class Subscription:
    frequency: str = "off"  # off | daily | weekly
    time: str = "09:00"
    weekday: int = 0  # Monday for weekly
    tickers: tuple[str, ...] = ()  # empty: the 3 largest positions

    def to_dict(self) -> dict:
        return {"frequency": self.frequency, "time": self.time, "weekday": self.weekday, "tickers": list(self.tickers)}

    @classmethod
    def from_dict(cls, d: dict | None) -> "Subscription":
        d = d or {}
        return cls(d.get("frequency", "off"), d.get("time", "09:00"), int(d.get("weekday", 0)),
                   tuple(d.get("tickers", [])))


class ChartService:
    def __init__(self, store: PrivateStore, tax, portfolio, prices: PriceFetch):
        self.store = store
        self.tax = tax  # TaxService
        self.portfolio = portfolio  # PortfolioService
        self.prices = prices

    # --- targets and subscriptions (personal: encrypted store) -------------------------------

    def targets(self, ticker: str) -> list[float]:
        return list(self.store.get("targets", {}).get(ticker.upper(), []))

    def set_targets(self, ticker: str, levels: list[float]) -> None:
        def change(all_targets):
            all_targets = dict(all_targets or {})
            if levels:
                all_targets[ticker.upper()] = sorted(levels)
            else:
                all_targets.pop(ticker.upper(), None)
            return all_targets

        self.store.update("targets", change, default={})

    def all_targets(self) -> dict[str, list[float]]:
        return {t: list(v) for t, v in self.store.get("targets", {}).items() if v}

    def target_crossings(self, ticker: str, price: float) -> list[tuple[float, str]]:
        """Target levels the price crossed since the last check: (level, "up" | "down"). The side of every level is
        remembered in the private store; the first check only remembers it."""
        ticker = ticker.upper()
        levels = self.targets(ticker)
        sides = self.store.get("target_sides", {})
        known = dict(sides.get(ticker, {}))
        crossed = []
        now = {}
        for level in levels:
            side = "above" if price >= level else "below"
            before = known.get(f"{level:g}")
            if before is not None and before != side:
                crossed.append((level, "up" if side == "above" else "down"))
            now[f"{level:g}"] = side
        if now != known:
            self.store.update("target_sides", lambda d: {**d, ticker: now}, default={})
        return crossed

    def subscription(self) -> Subscription:
        return Subscription.from_dict(self.store.get("chart_subscription"))

    def set_subscription(self, sub: Subscription) -> None:
        self.store.set("chart_subscription", sub.to_dict())

    # --- data -------------------------------------------------------------------------------

    def symbol(self, ticker: str) -> str:
        holding = self.portfolio.portfolio().get(ticker) if self.portfolio else None
        return holding.symbol if holding else ticker

    def name(self, ticker: str) -> str:
        holding = self.portfolio.portfolio().get(ticker) if self.portfolio else None
        return holding.name if holding else ""

    def held_tickers(self) -> list[str]:
        pos = positions(self.tax.lots(), self.tax.sales(), self.tax.splits())
        return sorted(t for t, p in pos.items() if p.quantity > 0)

    async def chart_data(self, ticker: str, period: str = "1y", today: date | None = None) -> tuple[ChartData, list[str]]:
        """(data, notes). Notes explain what could not be drawn."""
        ticker = ticker.upper()
        today = today or date.today()
        notes: list[str] = []
        closes, currency = await self.prices(self.symbol(ticker), RANGES.get(period, "1y"))
        if not closes:
            raise ValueError(f"немає цін для {ticker} ({self.symbol(ticker)})")
        pos = positions(self.tax.lots(), self.tax.sales(), self.tax.splits()).get(ticker)
        data = ChartData(ticker=ticker, name=self.name(ticker), currency=currency or "", closes=closes,
                         targets=self.targets(ticker))
        if pos and pos.quantity > 0:
            data.quantity = pos.quantity
            if pos.currency and currency and pos.currency != currency:
                notes.append(f"ціни в {currency}, покупки в {pos.currency}: середню ціну не показано")
            else:
                data.average_price = pos.average_price
                data.buys = pos.buys
            upcoming: dict[date, Decimal] = defaultdict(Decimal)
            for o in self.tax.open_lots().get(ticker, []):
                start = czech.first_exempt_day(o.lot.acquired)
                if start > today:
                    upcoming[start] += o.remaining
            data.tax_free_dates = sorted(upcoming.items())
        else:
            notes.append("позиції немає: показано лише ціну")
        return data, notes

    async def chart(self, ticker: str, period: str = "1y") -> tuple[bytes, ChartData, list[str]]:
        data, notes = await self.chart_data(ticker, period)
        return render(data), data, notes

    async def summary_rows(self, tickers: list[str]) -> list[tuple[str, Decimal, Decimal, float | None, str]]:
        """(ticker, quantity, average price, last price or None, currency) for a text summary."""
        pos = positions(self.tax.lots(), self.tax.sales(), self.tax.splits())
        rows = []
        for ticker in tickers:
            p = pos.get(ticker)
            if not p or p.quantity <= 0:
                continue
            try:
                closes, currency = await self.prices(self.symbol(ticker), "5d")
                last = closes[-1][1] if closes and currency == p.currency else None
            except Exception:
                last = None
            rows.append((ticker, p.quantity, p.average_price, last, p.currency))
        return rows

    def due(self, now_local: datetime, last_sent: str | None) -> bool:
        sub = self.subscription()
        if sub.frequency == "off":
            return False
        hh, mm = (int(x) for x in sub.time.split(":"))
        if (now_local.hour, now_local.minute) < (hh, mm) or last_sent == now_local.date().isoformat():
            return False
        return sub.frequency == "daily" or now_local.weekday() == sub.weekday

    def summary_tickers(self) -> list[str]:
        sub = self.subscription()
        if sub.tickers:
            return list(sub.tickers)
        holdings = sorted(self.portfolio.portfolio().holdings, key=lambda h: -(h.weight or 0)) if self.portfolio else []
        held = set(self.held_tickers())
        return [h.ticker for h in holdings if h.ticker in held][:3] or self.held_tickers()[:3]
