"""ETF constituents from the issuer's public holdings file.

Issuers publish daily holdings as CSV: iShares ("Detailed holdings and analytics" → CSV link on the
fund page), Invesco, Global X, Xtrackers and others. The parser looks for a header row with a
ticker (or name) column and a weight column, so it copes with the preamble lines iShares puts on
top. SPDR and Vanguard publish XLSX/JSON instead: enter their top positions manually
(`/etf <ETF> set AAPL 4.5, MSFT 4.1` or `constituents` in config/portfolio.toml).
"""

from __future__ import annotations

import csv
import io
import re

import httpx

from .models import Constituent

TICKER_COLUMNS = ("ticker", "symbol", "issuer ticker", "holding ticker", "ticker symbol")
NAME_COLUMNS = ("name", "security name", "holding", "holding name", "description", "company", "security")
WEIGHT_COLUMNS = ("weight (%)", "weight", "% of net assets", "% of fund", "weight %", "% weight", "percent of fund",
                  "market value weight", "weighting", "% of net assets (%)")
CLASS_COLUMNS = ("asset class", "asset type", "type")
NON_EQUITY = re.compile(r"cash|money market|futures|derivative|fx|currency|collateral", re.IGNORECASE)
KEEP = 50


def _find(header: list[str], names: tuple[str, ...]) -> int | None:
    lowered = [h.strip().lower() for h in header]
    for name in names:
        if name in lowered:
            return lowered.index(name)
    return None


def _number(value: str) -> float | None:
    cleaned = value.strip().replace("%", "").replace(",", "").replace(" ", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_holdings_csv(text: str) -> list[Constituent]:
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    for start, header in enumerate(rows):
        weight_col = _find(header, WEIGHT_COLUMNS)
        ticker_col = _find(header, TICKER_COLUMNS)
        name_col = _find(header, NAME_COLUMNS)
        if weight_col is not None and (ticker_col is not None or name_col is not None):
            break
    else:
        raise ValueError("no header with ticker/name and weight columns found")
    class_col = _find(header, CLASS_COLUMNS)

    out: list[Constituent] = []
    for row in rows[start + 1 :]:
        if len(row) <= weight_col:
            continue
        weight = _number(row[weight_col])
        if weight is None or weight <= 0:
            continue
        if class_col is not None and class_col < len(row) and NON_EQUITY.search(row[class_col]):
            continue
        ticker = row[ticker_col].strip().upper() if ticker_col is not None and ticker_col < len(row) else ""
        name = row[name_col].strip() if name_col is not None and name_col < len(row) else ""
        if ticker in ("", "-", "--") and not name:
            continue
        out.append(Constituent(ticker=ticker if ticker not in ("-", "--") else "", name=name, weight=weight))
    out.sort(key=lambda c: -c.weight)
    return out[:KEEP]


async def fetch_holdings(client: httpx.AsyncClient, url: str) -> list[Constituent]:
    response = await client.get(url)
    response.raise_for_status()
    return parse_holdings_csv(response.text)


def parse_manual(text: str) -> list[Constituent]:
    """"AAPL 4.5, MSFT 4.1, NVDA 3.9" -> constituents (bot command /etf X set ...)."""
    out = []
    for part in text.split(","):
        bits = part.split()
        if len(bits) < 2:
            raise ValueError(f"expected 'TICKER weight', got {part.strip()!r}")
        weight = _number(bits[-1])
        if weight is None or not 0 < weight <= 100:
            raise ValueError(f"bad weight in {part.strip()!r}")
        out.append(Constituent(ticker=bits[0].upper(), name=" ".join(bits[1:-1]), weight=weight))
    return sorted(out, key=lambda c: -c.weight)
