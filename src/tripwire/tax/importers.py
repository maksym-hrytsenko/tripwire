"""Broker CSV imports: Trading 212, Interactive Brokers (Flex trades) and a simple generic format.

Trading 212: History → Export CSV (choose all columns). Pies buy fractional shares, so every
monthly auto-invest becomes its own lot. Amounts are taken from "Total" in the account currency
(fees and FX conversion already included), which is what you actually paid or received.

Generic CSV (header required, comma or semicolon):
    date,ticker,side,quantity,price,currency,fees,broker,isin,ref
    2024-03-15,VUAA,buy,1.25,98.40,EUR,0,Trading 212,IE00BFMXXD54,
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from .models import Dividend, Lot, Sale, Split, dec


@dataclass
class ImportResult:
    broker: str
    lots: list[Lot] = field(default_factory=list)
    sales: list[Sale] = field(default_factory=list)
    dividends: list[Dividend] = field(default_factory=list)
    splits: list[Split] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)  # ticker -> instrument name
    skipped: dict[str, int] = field(default_factory=dict)  # action -> count
    errors: list[str] = field(default_factory=list)

    def skip(self, what: str) -> None:
        self.skipped[what] = self.skipped.get(what, 0) + 1


def _id(*parts: object) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:10]


def _date(value: str) -> date:
    value = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d", "%d.%m.%Y", "%d-%m-%Y",
                "%Y-%m-%d;%H:%M:%S", "%Y-%m-%d, %H:%M:%S", "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unknown date format: {value!r}")


def _reader(text: str) -> tuple[list[str], list[dict[str, str]]]:
    text = text.lstrip("﻿")
    sample = text[:2000]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in reader]
    return [h.strip() for h in reader.fieldnames or []], rows


def detect(header: list[str]) -> str:
    names = {h.lower() for h in header}
    if {"action", "no. of shares", "total"} <= names:
        return "trading212"
    if {"symbol", "quantity", "tradeprice"} <= names:
        return "ibkr"
    if {"date", "ticker", "side", "quantity", "price", "currency"} <= names:
        return "generic"
    raise ValueError("невідомий формат CSV: потрібен експорт Trading 212, IBKR Flex (Trades) або загальний формат "
                     "date,ticker,side,quantity,price,currency")


def import_csv(text: str) -> ImportResult:
    header, rows = _reader(text)
    kind = detect(header)
    return {"trading212": _trading212, "ibkr": _ibkr, "generic": _generic}[kind](rows)


def _num(row: dict[str, str], key: str) -> Decimal:
    value = row.get(key, "")
    if value in ("", "Not available"):
        return Decimal(0)
    return dec(value)


def _trading212(rows: list[dict[str, str]]) -> ImportResult:
    result = ImportResult("Trading 212")
    fee_columns = [k for k in (rows[0].keys() if rows else []) if
                   re.search(r"fee|stamp duty|transaction tax", k, re.IGNORECASE) and not k.lower().startswith("currency (")]
    split_legs: dict[tuple[str, str], dict[str, Decimal]] = {}
    for n, row in enumerate(rows, start=2):
        action = row.get("Action", "").lower()
        try:
            if action.startswith("stock split"):
                # "Stock split close" takes the old position away, "Stock split open" books the new one at the
                # same moment: a split, not a sale and a purchase (the time test keeps the purchase dates).
                leg = "close" if action.endswith("close") else "open"
                split_legs.setdefault((row["Ticker"].upper(), row["Time"]), {})[leg] = dec(row["No. of shares"])
            elif action.endswith("buy") or action.endswith("sell"):
                ticker = row["Ticker"].upper()
                shares = dec(row["No. of shares"])
                total = _num(row, "Total")
                currency = row.get("Currency (Total)") or row.get("Currency (Price / share)") or "EUR"
                fees = sum((_num(row, k) for k in fee_columns), Decimal(0))
                day = _date(row["Time"])
                ref = row.get("ID") or _id(row["Time"], ticker, shares, total)
                result.names.setdefault(ticker, row.get("Name", ""))
                if action.endswith("buy"):
                    result.lots.append(Lot(id=_id("lot", ref), ticker=ticker, acquired=day, quantity=shares,
                                           price=(total - fees) / shares, currency=currency, fees=fees,
                                           broker="Trading 212", isin=row.get("ISIN", ""), ref=ref))
                else:
                    result.sales.append(Sale(id=_id("sale", ref), ticker=ticker, sold=day, quantity=shares,
                                             price=(total + fees) / shares, currency=currency, fees=fees,
                                             broker="Trading 212", isin=row.get("ISIN", ""), ref=ref))
            elif action.startswith("dividend"):
                ticker = row["Ticker"].upper()
                shares, per_share = dec(row["No. of shares"]), dec(row["Price / share"])
                ref = row.get("ID") or _id(row["Time"], ticker, shares, per_share)
                result.dividends.append(Dividend(
                    id=_id("div", ref), ticker=ticker, paid=_date(row["Time"]), gross=shares * per_share,
                    withheld=_num(row, "Withholding tax"),
                    currency=row.get("Currency (Price / share)") or row.get("Currency (Withholding tax)") or "USD",
                    broker="Trading 212", ref=ref))
            else:
                result.skip(row.get("Action", "?"))
        except (KeyError, ValueError, InvalidOperation, ZeroDivisionError) as exc:
            result.errors.append(f"рядок {n}: {type(exc).__name__} {exc}")
    for (ticker, at), legs in split_legs.items():
        if set(legs) != {"open", "close"} or not legs["close"]:
            result.errors.append(f"поділ {ticker} {at}: немає пари open/close")
            continue
        ratio = split_ratio(legs["open"], legs["close"])
        ref = _id("split", ticker, at, legs["open"], legs["close"])
        result.splits.append(Split(id=_id("split", ref), ticker=ticker, day=_date(at), ratio=ratio, ref=ref))
    return result


def split_ratio(new: Decimal, old: Decimal) -> Decimal:
    """new / old, snapped to a simple ratio (4:1, 1:10, 3:2) when fractional shares blur it."""
    from fractions import Fraction

    exact = Fraction(new) / Fraction(old)
    simple = exact.limit_denominator(20)
    if abs(simple - exact) <= exact * Fraction(1, 1000):
        exact = simple
    return (Decimal(exact.numerator) / Decimal(exact.denominator)).quantize(Decimal("0.000001")).normalize()


def _ibkr(rows: list[dict[str, str]]) -> ImportResult:
    result = ImportResult("Interactive Brokers")
    for n, row in enumerate(rows, start=2):
        try:
            if row.get("AssetClass", "STK") not in ("STK", "FUND", "ETF", ""):
                result.skip(row.get("AssetClass", "?"))
                continue
            ticker = row["Symbol"].upper()
            qty = dec(row["Quantity"])
            price = dec(row["TradePrice"])
            currency = row.get("CurrencyPrimary") or row.get("Currency") or "USD"
            fees = abs(_num(row, "IBCommission"))
            day = _date(row.get("TradeDate") or row.get("Date/Time") or row["DateTime"])
            ref = row.get("TransactionID") or row.get("TradeID") or _id(day, ticker, qty, price)
            if qty > 0:
                result.lots.append(Lot(id=_id("lot", ref), ticker=ticker, acquired=day, quantity=qty, price=price,
                                       currency=currency, fees=fees, broker="Interactive Brokers",
                                       isin=row.get("ISIN", ""), ref=ref))
            elif qty < 0:
                result.sales.append(Sale(id=_id("sale", ref), ticker=ticker, sold=day, quantity=-qty, price=price,
                                         currency=currency, fees=fees, broker="Interactive Brokers",
                                         isin=row.get("ISIN", ""), ref=ref))
        except (KeyError, ValueError, InvalidOperation) as exc:
            result.errors.append(f"рядок {n}: {type(exc).__name__} {exc}")
    return result


def _generic(rows: list[dict[str, str]]) -> ImportResult:
    result = ImportResult("CSV")
    for n, row in enumerate(rows, start=2):
        try:
            low = {k.lower(): v for k, v in row.items()}
            ticker = low["ticker"].upper()
            qty, price = dec(low["quantity"]), dec(low["price"])
            day = _date(low["date"])
            fees = dec(low.get("fees") or 0)
            ref = low.get("ref") or _id(day, ticker, low["side"], qty, price)
            common = dict(ticker=ticker, quantity=qty, price=price, currency=low["currency"].upper(), fees=fees,
                          broker=low.get("broker", ""), isin=low.get("isin", ""), ref=ref)
            side = low["side"].lower()
            if side in ("buy", "b", "koupě", "nákup"):
                result.lots.append(Lot(id=_id("lot", ref), acquired=day, **common))
            elif side in ("sell", "s", "prodej"):
                result.sales.append(Sale(id=_id("sale", ref), sold=day, **common))
            else:
                result.skip(side)
        except (KeyError, ValueError, InvalidOperation) as exc:
            result.errors.append(f"рядок {n}: {type(exc).__name__} {exc}")
    return result
