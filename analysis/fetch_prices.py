"""Price history for the study.

    python -m analysis.fetch_prices            # NVDA and QQQ from Yahoo; BTC/ETH minute series from Binance

- BTC, ETH: 1-minute closes since 2020 from Binance public data dumps (analysis/archives.py, cached as float32).
- NVDA (and QQQ as the market reference): the Yahoo Finance chart API, the same free keyless source the bot
  already uses for reactions (docs/MARKET_DATA.md). Yahoo keeps 1-hour bars for 730 days (with pre- and
  after-market trading), 15-minute bars for 60 days and daily bars for the whole history.
  Stooq has only daily bars; Alpha Vantage, Twelve Data and Polygon need a key and limit history on free plans.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import httpx

from .archives import EPOCH, fetch_minutes
from .common import DATA, STUDY_END, UTC, client, ensure_dirs, get

YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15"
PLAN = {"1d": {"period1": "946684800", "period2": str(int(STUDY_END.timestamp()))}, "1h": {"range": "730d", "includePrePost": "true"},
        "15m": {"range": "60d", "includePrePost": "true"}}


def fetch_yahoo(symbol: str, refresh: bool = False) -> None:
    with client() as http:
        http.headers["User-Agent"] = BROWSER_UA
        for interval, params in PLAN.items():
            out = DATA / f"yahoo-{symbol}-{interval}.json"
            if out.exists() and not refresh:
                continue
            response = get(http, YAHOO.format(symbol=symbol), params={"interval": interval, **params})
            response.raise_for_status()
            result = response.json()["chart"]["result"][0]
            quote = result["indicators"]["quote"][0]
            bars = [[t, c] for t, c in zip(result["timestamp"], quote["close"]) if c is not None]
            out.write_text(json.dumps({"symbol": symbol, "interval": interval, "bars": bars}))
            first = datetime.fromtimestamp(bars[0][0], UTC)
            print(symbol, interval, len(bars), "bars from", first.date())


async def fetch_crypto() -> None:
    async with httpx.AsyncClient(timeout=60) as http:
        for symbol in ("BTCUSDT", "ETHUSDT"):
            out = DATA / f"{symbol}-1m.f32"
            if out.exists() and out.stat().st_size // 4 >= (STUDY_END - EPOCH).total_seconds() // 60 - 1:
                continue  # cached up to the study end
            await fetch_minutes(http, symbol, DATA / f"{symbol}-1m.f32", until=STUDY_END - timedelta(minutes=1))


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="download the Yahoo bars again (quarterly review)")
    args = ap.parse_args(argv)
    ensure_dirs()
    for symbol in ("NVDA", "QQQ"):
        fetch_yahoo(symbol, refresh=args.refresh)
    asyncio.run(fetch_crypto())  # minute closes resume from the end of the cached series


if __name__ == "__main__":
    main()
