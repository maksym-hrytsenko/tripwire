"""Trading 212 "Activity statement" PDF (Выписка / Statement), any period.

Layout (one account, both pies together), studied on real statements in Russian:

- header: "Создано Trading 212 Markets Ltd. …, охватывая с 30.06.2025 21:00 (UTC) по 29.11.2026 21:59 (UTC)"
- "Счет Invest — совершенные сделки": time | ticker | ISIN | order id | Купить/Продать | quantity |
  price (with currency) | value | order type | venue | session | FX rate | FX fee | exchange and state
  fees | profit | total in the account currency. A stock split is a sell + buy pair at the same second
  with order type "Дробление акций".
- "сводка открытых позиций": ticker | ISIN | quantity | average price | price | … | value in account currency
- "транзакции и дивиденды": deposits, currency exchange and its fees; then "Дивиденды": ticker | ISIN |
  country | shares | pay date | per share | gross | WHT rate | WHT | FX rate | net in account currency.

Numbers use a decimal comma and spaces (also non-breaking) between thousands; London prices may be in
pence ("5 368 p"). Words are matched in Russian, Ukrainian, English and Czech so another app language
still parses; unknown rows are reported, never guessed.
"""

from __future__ import annotations

import hashlib
import io
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from pypdf import PdfReader

from ..tax.models import Dividend, Lot, Sale, Split
from .models import CashMove, ImportBatch, PositionSnapshot

BROKER = "Trading 212"
LOCAL_TZ = ZoneInfo("Europe/Prague")

BUY = {"купить", "купити", "buy", "koupit", "nákup", "kauf"}
SELL = {"продать", "продати", "sell", "prodat", "prodej", "verkauf"}
SPLIT_WORDS = ("дробление", "поділ", "дроблення", "split", "rozdělení", "rozdeleni")
SESSION_WORDS = ("торговли", "торгівлі", "trading", "obchodní", "обычные часы", "звичайні години", "regular hours")

SECTION_TRADES = ("совершенные сделки", "виконані угоди", "executed trades", "completed trades", "provedené obchody")
SECTION_POSITIONS = ("открытых позиций", "відкритих позицій", "open positions", "otevřených pozic")
SECTION_CASH = ("разбивка по денежным средствам", "розбивка за коштами", "cash breakdown", "rozpis hotovosti")
SECTION_TRANSACTIONS = {"транзакции", "транзакції", "transactions", "transakce"}
SECTION_DIVIDENDS = {"дивиденды", "дивіденди", "dividends", "dividendy"}
SECTION_END = {"глоссарий", "глосарій", "glossary", "glosář", "раскрытие информации", "disclosures"}

CURRENCY = {"€": "EUR", "$": "USD", "£": "GBP", "p": "GBX", "kč": "CZK", "chf": "CHF", "zł": "PLN"}
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")
PERIOD_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4}) (\d{2}:\d{2}) \(UTC\)\D+?(\d{2}\.\d{2}\.\d{4}) (\d{2}:\d{2}) \(UTC\)")
AMOUNT_RE = re.compile(r"^(-?[\d\s.,]*\d)\s*([^\d\s(]+)?")


class NotAStatement(ValueError):
    pass


def pdf_lines(data: bytes) -> list[list[str]]:
    """Text of every page as rows of cells (columns are separated by runs of spaces)."""
    reader = PdfReader(io.BytesIO(data))
    rows: list[list[str]] = []
    for page in reader.pages:
        for line in page.extract_text(extraction_mode="layout").splitlines():
            line = line.replace(" ", " ").strip()
            if line:
                rows.append([c.strip() for c in re.split(r" {2,}", line) if c.strip()])
    return rows


def number(text: str) -> Decimal:
    cleaned = text.replace(" ", "").replace(" ", "").strip()
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    else:
        cleaned = cleaned.replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {text!r}") from exc


def amount(text: str) -> tuple[Decimal, str]:
    """'6 183,98 p' -> (61.8398, 'GBP'); '0,18 €' -> (0.18, 'EUR'); '-' -> (0, '')."""
    text = text.replace(" ", " ").strip()
    if text in ("-", "—", ""):
        return Decimal(0), ""
    match = AMOUNT_RE.match(text)
    if not match:
        raise ValueError(f"not an amount: {text!r}")
    value = number(match.group(1))
    symbol = (match.group(2) or "").strip().lower()
    currency = CURRENCY.get(symbol, symbol.upper())
    if currency == "GBX":
        return value / 100, "GBP"
    return value, currency


def _ref(*parts: object) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _section(cells: list[str], current: str) -> str:
    joined = " ".join(cells).lower()
    if any(k in joined for k in SECTION_TRADES):
        return "trades"
    if any(k in joined for k in SECTION_POSITIONS):
        return "positions"
    if any(k in joined for k in SECTION_CASH):
        return "cash"
    if len(cells) == 1 and cells[0].lower() in SECTION_TRANSACTIONS:
        return "transactions"
    if len(cells) == 1 and cells[0].lower() in SECTION_DIVIDENDS:
        return "dividends"
    if len(cells) == 1 and cells[0].lower() in SECTION_END:
        return "end"
    return current


def is_statement(rows: list[list[str]]) -> bool:
    head = " ".join(" ".join(r) for r in rows[:40]).lower()
    return "trading 212" in head and bool(PERIOD_RE.search(" ".join(" ".join(r) for r in rows[:40])))


def parse_statement(data: bytes) -> ImportBatch:
    return parse_rows(pdf_lines(data))


def parse_rows(rows: list[list[str]]) -> ImportBatch:
    """The statement as rows of cells (what pdf_lines extracts); separate for tests and fixtures."""
    if not is_statement(rows):
        raise NotAStatement("not a Trading 212 activity statement")
    batch = ImportBatch(broker=BROKER, source="trading212-statement-pdf")
    head = " ".join(" ".join(r) for r in rows[:40])
    period = PERIOD_RE.search(head)
    if period:
        start = datetime.strptime(f"{period.group(1)} {period.group(2)}", "%d.%m.%Y %H:%M").replace(tzinfo=timezone.utc)
        end = datetime.strptime(f"{period.group(3)} {period.group(4)}", "%d.%m.%Y %H:%M").replace(tzinfo=timezone.utc)
        # The boundaries are midnights in the app's time zone (22:00/21:00 UTC); ±12 h lands on the right day.
        batch.period_start = (start + timedelta(hours=12)).date()
        batch.period_end = (end - timedelta(hours=12)).date()

    section = ""
    split_legs: dict[tuple[str, str], dict[str, tuple[Decimal, str]]] = {}
    for cells in rows:
        section = _section(cells, section)
        if section == "end":
            break
        try:
            if section == "trades" and len(cells) >= 8 and DATETIME_RE.match(cells[0]) and ISIN_RE.match(cells[2]):
                _trade(batch, cells, split_legs)
            elif section == "positions" and len(cells) >= 8 and ISIN_RE.match(cells[1]):
                _position(batch, cells)
            elif section == "dividends" and len(cells) >= 9 and ISIN_RE.match(cells[1]):
                _dividend(batch, cells)
            elif section == "transactions" and len(cells) >= 3 and DATETIME_RE.match(cells[0]):
                _cash(batch, cells)
        except (ValueError, IndexError, InvalidOperation, ZeroDivisionError) as exc:
            batch.problems.append(f"{section}: {' | '.join(cells)[:120]} ({exc})")

    for (ticker, at), legs in split_legs.items():
        if "sell" not in legs or "buy" not in legs:
            batch.problems.append(f"split {ticker} {at}: incomplete pair")
            continue
        ratio = legs["buy"][0] / legs["sell"][0]
        batch.splits.append(Split(id=_ref("split", legs["sell"][1], legs["buy"][1]), ticker=ticker,
                                  day=date.fromisoformat(at[:10]), ratio=ratio.quantize(Decimal("0.000001")),
                                  ref=f"{legs['sell'][1]}+{legs['buy'][1]}"))
    return batch


def _trade(batch: ImportBatch, cells: list[str], split_legs: dict) -> None:
    at, ticker, isin, order_id, direction = cells[0], cells[1].upper(), cells[2], cells[3], cells[4].lower()
    quantity = number(cells[5])
    price, price_currency = amount(cells[6])
    order_type = cells[8].lower() if len(cells) > 8 else ""
    tail = [c for c in cells[9:] if not any(w in c.lower() for w in SESSION_WORDS)]
    if len(tail) < 5:
        raise ValueError("too few columns")
    fx_fee, _ = amount(tail[-4])
    other_fees, _ = amount(tail[-3])
    total, account_currency = amount(tail[-1])
    account_currency = account_currency or batch.account_currency
    batch.account_currency = account_currency
    batch.names.setdefault(ticker, ticker)
    batch.isins[ticker] = isin
    if any(w in order_type for w in SPLIT_WORDS):
        side = "buy" if direction in BUY else "sell"
        split_legs.setdefault((ticker, at), {})[side] = (quantity, order_id)
        return
    fees = abs(fx_fee) + abs(other_fees)
    # Execution times are UTC; the tax date is the Czech calendar day.
    day = datetime.fromisoformat(at).replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).date()
    places = Decimal("0.0000000001")
    if direction in BUY:
        batch.lots.append(Lot(
            id=_ref("lot", order_id, at), ticker=ticker, acquired=day, quantity=quantity,
            price=((total - fees) / quantity).quantize(places), currency=account_currency, fees=fees, broker=BROKER, isin=isin,
            ref=f"t212:{order_id}:{at}", instrument_price=price, instrument_currency=price_currency,
        ))
    elif direction in SELL:
        batch.sales.append(Sale(
            id=_ref("sale", order_id, at), ticker=ticker, sold=day, quantity=quantity,
            price=((total + fees) / quantity).quantize(places), currency=account_currency, fees=fees, broker=BROKER, isin=isin,
            ref=f"t212:{order_id}:{at}", instrument_price=price, instrument_currency=price_currency,
        ))
    else:
        raise ValueError(f"unknown direction {cells[4]!r}")


def _position(batch: ImportBatch, cells: list[str]) -> None:
    ticker, isin = cells[0].upper(), cells[1]
    avg, currency = amount(cells[3])
    value, _ = amount(cells[-1])
    batch.positions.append(PositionSnapshot(ticker, isin, number(cells[2]), avg, currency, value))
    batch.isins[ticker] = isin


def _dividend(batch: ImportBatch, cells: list[str]) -> None:
    ticker, isin = cells[0].upper(), cells[1]
    paid = datetime.strptime(cells[4], "%d.%m.%Y %H:%M")
    gross, currency = amount(cells[6])
    withheld, _ = amount(cells[8])
    batch.dividends.append(Dividend(
        id=_ref("div", isin, cells[4]), ticker=ticker, paid=paid.date(), gross=gross, withheld=withheld,
        currency=currency or batch.account_currency, broker=BROKER, ref=f"t212div:{isin}:{cells[4]}",
    ))


def _cash(batch: ImportBatch, cells: list[str]) -> None:
    at = datetime.fromisoformat(cells[0])
    note = cells[1]
    value, currency = amount(cells[-1])
    low = note.lower()
    if "комис" in low or "fee" in low or "poplat" in low:
        kind = "fee"
    elif "обмен" in low or "обмін" in low or "exchange" in low or "směn" in low:
        kind = "fx"
    elif "депозит" in low or "deposit" in low or "vklad" in low or "adyen" in low or "пополн" in low:
        kind = "deposit"
    elif "вывод" in low or "виведен" in low or "withdraw" in low or "výběr" in low:
        kind = "withdrawal"
    elif "процент" in low or "interest" in low or "úrok" in low:
        kind = "interest"
    else:
        kind = "other"
    batch.cash.append(CashMove(id=_ref("cash", cells[0], note, cells[-1]), at=at, kind=kind, amount=value,
                               currency=currency or batch.account_currency, note=note,
                               ref=f"t212cash:{cells[0]}:{note}:{cells[-1]}"))
