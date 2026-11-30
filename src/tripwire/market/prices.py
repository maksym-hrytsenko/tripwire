"""Price bars from market data providers, plus a deterministic simulator for tests and demos.

Providers (free, no key):
- yahoo:   Yahoo Finance chart API (unofficial). 1m bars for the last 7 days, 5m for 60 days,
           1h for 730 days. US indices and FX about real time, futures and EU exchanges 10–15 min late.
- binance: public klines. Real time, weight 2 per request out of 6000/min.
Details and alternatives: docs/MARKET_DATA.md.
"""

from __future__ import annotations

import math
import random
import zlib
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

import httpx

INTERVALS = {"1m": timedelta(minutes=1), "5m": timedelta(minutes=5), "1h": timedelta(hours=1)}


@dataclass(frozen=True)
class Bar:
    start: datetime
    close: float


class PriceProvider(Protocol):
    async def bars(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]: ...


class PriceError(RuntimeError):
    pass


class YahooChartProvider:
    URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def bars(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]:
        params = {
            "interval": interval if interval != "1h" else "60m",
            "period1": str(int(start.timestamp())),
            "period2": str(int(end.timestamp())),
            "includePrePost": "false",
        }
        response = await self._client.get(self.URL.format(symbol=symbol), params=params)
        response.raise_for_status()
        return parse_yahoo(response.json())


def parse_yahoo_quote(payload: dict) -> tuple[float, str]:
    """Last price and its currency from a chart response; London pence (GBp) become pounds."""
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        raise PriceError("no quote")
    meta = results[0].get("meta") or {}
    price, currency = meta.get("regularMarketPrice"), meta.get("currency") or ""
    if price is None:
        raise PriceError("no quote")
    if currency in ("GBp", "GBX"):
        return float(price) / 100, "GBP"
    return float(price), currency.upper()


async def yahoo_quote(client: httpx.AsyncClient, symbol: str) -> tuple[float, str]:
    response = await client.get(YahooChartProvider.URL.format(symbol=symbol), params={"interval": "1d", "range": "5d"})
    response.raise_for_status()
    return parse_yahoo_quote(response.json())


def parse_yahoo_daily(payload: dict) -> tuple[list[tuple[date, float]], str]:
    """Daily closes and the quote currency; London pence (GBp) become pounds."""
    bars = parse_yahoo(payload)
    meta = ((payload.get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
    currency = meta.get("currency") or ""
    factor = 0.01 if currency in ("GBp", "GBX") else 1.0
    currency = "GBP" if currency in ("GBp", "GBX") else currency.upper()
    closes: dict = {}
    for bar in bars:
        closes[bar.start.date()] = bar.close * factor
    return sorted(closes.items()), currency


async def yahoo_daily(client: httpx.AsyncClient, symbol: str, range_: str = "1y") -> tuple[list, str]:
    response = await client.get(YahooChartProvider.URL.format(symbol=symbol), params={"interval": "1d", "range": range_})
    response.raise_for_status()
    return parse_yahoo_daily(response.json())


def parse_yahoo(payload: dict) -> list[Bar]:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise PriceError(str(chart["error"].get("description") or chart["error"]))
    results = chart.get("result") or []
    if not results:
        return []
    result = results[0]
    stamps = result.get("timestamp") or []
    quotes = (result.get("indicators") or {}).get("quote") or [{}]
    closes = quotes[0].get("close") or []
    bars = [
        Bar(datetime.fromtimestamp(ts, tz=timezone.utc), float(close))
        for ts, close in zip(stamps, closes)
        if close is not None and not math.isnan(close)
    ]
    bars.sort(key=lambda b: b.start)
    return bars


class BinanceProvider:
    URL = "https://api.binance.com/api/v3/klines"
    LIMIT = 1000

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def bars(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]:
        out: list[Bar] = []
        cursor = int(start.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)
        while cursor < end_ms:
            params = {"symbol": symbol, "interval": interval, "startTime": str(cursor), "endTime": str(end_ms),
                      "limit": str(self.LIMIT)}
            response = await self._client.get(self.URL, params=params)
            response.raise_for_status()
            chunk = parse_binance(response.json())
            if not chunk:
                break
            out.extend(chunk)
            cursor = int(chunk[-1].start.timestamp() * 1000) + 1
            if len(chunk) < self.LIMIT:
                break
        return out


def parse_binance(payload: list) -> list[Bar]:
    return [Bar(datetime.fromtimestamp(row[0] / 1000, tz=timezone.utc), float(row[4])) for row in payload]


class SimulatedPrices:
    """Deterministic random walk per symbol with a U-shaped intraday volatility profile and
    injectable shocks. Session assets trade 14:30–21:00 UTC on weekdays; others trade 24/7.

    Used by `tripwire simulate-market`, `tripwire run --simulation` and the tests.
    """

    def __init__(self, *, seed: int = 7, origin: datetime | None = None, daily_vol: float = 0.01,
                 session_symbols: set[str] | None = None, bases: dict[str, float] | None = None):
        self.seed = seed
        default_origin = datetime.now(timezone.utc).replace(hour=0, minute=0) - timedelta(days=120)
        self.origin = (origin or default_origin).replace(second=0, microsecond=0)
        self.daily_vol = daily_vol
        self.session_symbols = session_symbols or set()
        self.bases = bases or {}
        self._shocks: dict[str, list[tuple[datetime, float, timedelta]]] = {}
        self._paths: dict[str, list[float]] = {}

    def shock(self, symbol: str, at: datetime, pct: float, over: timedelta = timedelta(minutes=10)) -> None:
        """Move `symbol` by `pct` percent, spread linearly over `over` starting at `at`."""
        self._shocks.setdefault(symbol, []).append((at, pct, over))

    def _trading(self, symbol: str, when: datetime) -> bool:
        if symbol not in self.session_symbols:
            return True
        minutes = when.hour * 60 + when.minute
        return when.weekday() < 5 and 14 * 60 + 30 <= minutes < 21 * 60

    def _path(self, symbol: str, minutes: int) -> list[float]:
        """Cumulative log-returns per minute from the origin (noise only, cached and extended lazily)."""
        path = self._paths.setdefault(symbol, [0.0])
        if len(path) > minutes:
            return path
        rng = random.Random(zlib.crc32(f"{self.seed}:{symbol}:{len(path)}".encode()))
        per_minute = self.daily_vol / math.sqrt(24 * 60)
        while len(path) <= minutes:
            t = self.origin + timedelta(minutes=len(path))
            hour = t.hour + t.minute / 60
            profile = 1.0 + 0.8 * math.cos((hour - 2) / 24 * 2 * math.pi) ** 2  # busier at some hours
            step = rng.gauss(0.0, per_minute * profile) if self._trading(symbol, t) else 0.0
            path.append(path[-1] + step)
        return path

    def price(self, symbol: str, when: datetime) -> float:
        minutes = int((when - self.origin).total_seconds() // 60)
        if minutes < 0:
            raise PriceError("before simulation origin")
        log_price = self._path(symbol, minutes)[minutes]
        for at, pct, over in self._shocks.get(symbol, []):
            if when >= at:
                frac = min(1.0, (when - at) / over) if over.total_seconds() else 1.0
                log_price += math.log(1 + pct / 100) * frac
        base = self.bases.get(symbol) or 100.0 + (zlib.crc32(symbol.encode()) % 900)
        return base * math.exp(log_price)

    async def bars(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]:
        step = INTERVALS[interval]
        t = max(start, self.origin).replace(second=0, microsecond=0)
        if interval == "1h":
            t = t.replace(minute=0)
        elif interval == "5m":
            t = t.replace(minute=t.minute - t.minute % 5)
        bars = []
        limit = min(end, datetime.now(timezone.utc))
        while t + step <= limit:
            if self._trading(symbol, t):
                bars.append(Bar(t, self.price(symbol, t + step - timedelta(minutes=1))))
            t += step
        return bars


class ProviderRouter:
    """Maps the provider name stored with each asset to an implementation."""

    def __init__(self, providers: dict[str, PriceProvider]):
        self._providers = providers

    def get(self, name: str) -> PriceProvider:
        provider = self._providers.get(name)
        if provider is None:
            raise PriceError(f"no price provider {name!r}")
        return provider


def price_at(bars: list[Bar], ends: list[datetime], when: datetime, interval: timedelta,
             max_staleness: timedelta) -> tuple[float, datetime] | None:
    """Close of the last bar that finished by `when`, if it finished no earlier than `max_staleness` before."""
    i = bisect_right(ends, when) - 1
    if i < 0:
        return None
    if when - ends[i] > max_staleness:
        return None
    return bars[i].close, ends[i]


def bar_ends(bars: list[Bar], interval: timedelta) -> list[datetime]:
    return [b.start + interval for b in bars]
