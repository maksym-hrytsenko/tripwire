"""Lots, sales and dividends in the encrypted store, plus imports, plans, reports and reminders."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import httpx

from ..private import PrivateStore
from . import czech
from .fx import CnbRates
from .importers import ImportResult, import_csv
from .models import Dividend, Lot, Sale, Split

log = logging.getLogger(__name__)

REMINDER_DAYS = (30, 7, 0)  # before a lot passes the time test
WAIT_HORIZON = 90  # days: "waiting would save tax" looks this far ahead


@dataclass
class ImportSummary:
    broker: str
    lots_added: int
    sales_added: int
    dividends_added: int
    duplicates: int
    new_tickers: list[str]
    skipped: dict[str, int]
    errors: list[str]


class TaxService:
    def __init__(self, store: PrivateStore, fx: CnbRates, *, rate: Decimal = czech.RATE_BASIC,
                 include_exempt_in_value_test: bool = True):
        self.store = store
        self.fx = fx
        self.rate = rate
        self.include_exempt = include_exempt_in_value_test

    # --- data ----------------------------------------------------------------------------

    def lots(self) -> list[Lot]:
        return [Lot.from_dict(d) for d in self.store.get("lots", [])]

    def sales(self) -> list[Sale]:
        return [Sale.from_dict(d) for d in self.store.get("sales", [])]

    def dividends(self) -> list[Dividend]:
        return [Dividend.from_dict(d) for d in self.store.get("dividends", [])]

    def splits(self) -> list[Split]:
        return [Split.from_dict(d) for d in self.store.get("splits", [])]

    def add_lot(self, lot: Lot) -> Lot:
        lot.id = lot.id or uuid.uuid4().hex[:8]
        if lot.quantity <= 0 or lot.price < 0:
            raise ValueError("кількість має бути більшою за 0, ціна не від'ємна")
        self.store.update("lots", lambda rows: [*rows, lot.to_dict()], default=[])
        return lot

    def add_sale(self, sale: Sale) -> Sale:
        sale.id = sale.id or uuid.uuid4().hex[:8]
        held = sum((o.remaining for o in self.open_lots().get(sale.ticker, [])), Decimal(0))
        if sale.quantity <= 0 or sale.quantity > held:
            raise ValueError(f"можна продати до {held.normalize()} шт. {sale.ticker}")
        self.store.update("sales", lambda rows: [*rows, sale.to_dict()], default=[])
        return sale

    def remove(self, item_id: str) -> str:
        for section in ("lots", "sales", "dividends", "splits"):
            rows = self.store.get(section, [])
            kept = [r for r in rows if r["id"] != item_id]
            if len(kept) != len(rows):
                self.store.set(section, kept)
                return section
        raise ValueError(f"запису {item_id} немає")

    def import_text(self, text: str, known_tickers: set[str] | None = None) -> ImportSummary:
        result: ImportResult = import_csv(text)
        counts = {}
        duplicates = 0
        for section, items in (("lots", result.lots), ("sales", result.sales), ("dividends", result.dividends),
                               ("splits", result.splits)):
            existing = {r.get("ref") for r in self.store.get(section, []) if r.get("ref")}
            fresh = [i for i in items if not i.ref or i.ref not in existing]
            duplicates += len(items) - len(fresh)
            counts[section] = len(fresh)
            if fresh:
                self.store.update(section, lambda rows, fresh=fresh: [*rows, *(i.to_dict() for i in fresh)], default=[])
        tickers = sorted({lot.ticker for lot in result.lots} - (known_tickers or set()))
        return ImportSummary(result.broker, counts["lots"], counts["sales"], counts["dividends"], duplicates,
                             tickers, result.skipped, result.errors)

    # --- maths -----------------------------------------------------------------------------

    def fx_days(self, extra: set[date] | None = None) -> set[date]:
        days = {l.acquired for l in self.lots() if l.currency != "CZK" and l.fx_czk is None}
        days |= {s.sold for s in self.sales() if s.currency != "CZK" and s.fx_czk is None}
        days |= {d.paid for d in self.dividends() if d.currency != "CZK"}
        return days | (extra or set())

    async def prefetch_fx(self, client: httpx.AsyncClient, extra: set[date] | None = None) -> int:
        return await self.fx.prefetch(client, self.fx_days(extra))

    def open_lots(self) -> dict[str, list[czech.OpenLot]]:
        _, open_lots = czech.replay(self.lots(), self.sales(), self.fx, self.splits())
        return open_lots

    def plan(self, ticker: str, quantity: Decimal, day: date, price: Decimal, currency: str) -> czech.SalePlan:
        return czech.plan_sale(self.lots(), self.sales(), ticker.upper(), quantity, day, price, currency, self.fx,
                               rate=self.rate, include_exempt_in_value_test=self.include_exempt,
                               splits=self.splits())

    def report(self, year: int) -> czech.YearReport:
        results, _ = czech.replay(self.lots(), self.sales(), self.fx, self.splits())
        return czech.year_report(results, year, rate=self.rate, include_exempt_in_value_test=self.include_exempt,
                                 dividends=self.dividends(), fx=self.fx)

    # --- reminders ---------------------------------------------------------------------------

    def due_reminders(self, today: date, prices: dict[str, tuple[Decimal, str]] | None = None
                      ) -> list[tuple[str, czech.Upcoming]]:
        """(kind, lot) pairs not sent before: "soon30", "soon7", "today", "wait" (waiting saves tax)."""
        sent = set(self.store.get("reminders_sent", []))
        out = []
        horizon = max(max(REMINDER_DAYS), WAIT_HORIZON)
        for up in czech.upcoming_exemptions(self.open_lots(), today, horizon, self.fx, prices, self.rate):
            kind = None
            if up.days_left == 0:
                kind = "today"
            elif up.days_left <= 7:
                kind = "soon7"
            elif up.days_left <= 30:
                kind = "soon30"
            if kind and f"{kind}:{up.lot.id}" not in sent:
                out.append((kind, up))
            if up.tax_if_sold_now_czk and up.tax_if_sold_now_czk >= 100 and f"wait:{up.lot.id}" not in sent:
                out.append(("wait", up))
        return out

    def mark_sent(self, keys: list[str]) -> None:
        self.store.update("reminders_sent", lambda rows: sorted({*rows, *keys}), default=[])

    def next_exemptions(self, today: date, limit: int = 10) -> list[czech.Upcoming]:
        return czech.upcoming_exemptions(self.open_lots(), today, 3 * 366, self.fx)[:limit]


def reminder_key(kind: str, up: czech.Upcoming) -> str:
    return f"{kind}:{up.lot.id}"


def days_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дні"
    return "днів"
