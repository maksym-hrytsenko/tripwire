"""Candles from free public sources without keys: Binance (spot klines, data dumps) and the Yahoo chart API."""

from __future__ import annotations

import csv
import io
import time
import zipfile

import httpx

BINANCE_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_DUMP = "https://data.binance.vision/data/spot/monthly/klines/{symbol}/{interval}/{symbol}-{interval}-{month}.zip"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
BINANCE_SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
YAHOO_SYMBOLS = {"NVDA": "NVDA", "QQQ": "QQQ"}
BROWSER_UA = "Mozilla/5.0"  # Yahoo rejects obvious bot user agents (the bot does the same, market/prices.py)


def _seconds(raw: float) -> int:
    """Binance open times: milliseconds, and microseconds in spot data dumps since 2025."""
    raw = float(raw)
    return int(raw / 1_000_000) if raw > 1e14 else int(raw / 1000)


def parse_binance(payload: list) -> list[tuple]:
    return [(_seconds(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in payload]


def read_binance_dump(data: bytes) -> list[tuple]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        name = zf.namelist()[0]
        text = zf.read(name).decode()
    rows = []
    for rec in csv.reader(io.StringIO(text)):
        if not rec or not rec[0][:1].isdigit():  # some dumps have a header line
            continue
        rows.append((_seconds(rec[0]), float(rec[1]), float(rec[2]), float(rec[3]), float(rec[4]), float(rec[5])))
    return rows


def binance_since(http: httpx.Client, asset: str, start: int, *, interval: str = "1m", end: int | None = None,
                  pause: float = 0.2) -> list[tuple]:
    """Klines from `start` (unix seconds) to now; 1000 per request (weight 2 of 6000 per minute)."""
    out: list[tuple] = []
    cursor = start
    end = end or int(time.time())
    while cursor < end:
        response = http.get(BINANCE_KLINES, params={"symbol": BINANCE_SYMBOLS[asset], "interval": interval,
                                                    "startTime": cursor * 1000, "limit": 1000})
        response.raise_for_status()
        chunk = parse_binance(response.json())
        if not chunk:
            break
        out.extend(r for r in chunk if r[0] <= end)
        nxt = chunk[-1][0] + 60
        if nxt <= cursor or len(chunk) < 1000:
            break
        cursor = nxt
        time.sleep(pause)
    return out


def parse_yahoo(payload: dict) -> list[tuple]:
    result = payload["chart"]["result"][0]
    times = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    rows = []
    for i, t in enumerate(times):
        o, h, l, c, v = (quote[k][i] if quote.get(k) else None for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        rows.append((int(t), float(o), float(h), float(l), float(c), float(v or 0)))
    return rows


def yahoo_bars(http: httpx.Client, asset: str, interval: str, **params: str) -> list[tuple]:
    response = http.get(YAHOO_CHART.format(symbol=YAHOO_SYMBOLS[asset]), params={"interval": interval, **params},
                        headers={"User-Agent": BROWSER_UA})
    response.raise_for_status()
    return parse_yahoo(response.json())
