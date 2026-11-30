"""A normalized import batch: what one broker file contains, before it is written anywhere."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..tax.models import Dividend, Lot, Sale, Split, dec


@dataclass
class CashMove:
    """Deposits, withdrawals, currency exchange, interest, fees: kept for the record, not for tax lots."""

    id: str
    at: datetime
    kind: str  # deposit | withdrawal | fx | fee | interest | other
    amount: Decimal
    currency: str
    note: str = ""
    ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "at": self.at.isoformat(), "kind": self.kind, "amount": str(self.amount),
                "currency": self.currency, "note": self.note, "ref": self.ref}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CashMove":
        return cls(id=d["id"], at=datetime.fromisoformat(d["at"]), kind=d["kind"], amount=dec(d["amount"]),
                   currency=d["currency"], note=d.get("note", ""), ref=d.get("ref", ""))


@dataclass
class PositionSnapshot:
    """An open position as the broker reports it at the end of the statement (used to cross-check)."""

    ticker: str
    isin: str
    quantity: Decimal
    average_price: Decimal | None  # in the instrument currency
    currency: str
    value_account: Decimal | None = None  # market value in the account currency


@dataclass
class ImportBatch:
    broker: str
    source: str  # trading212-statement-pdf | trading212-csv | ibkr-csv | generic-csv
    period_start: date | None = None
    period_end: date | None = None
    account_currency: str = "EUR"
    lots: list[Lot] = field(default_factory=list)
    sales: list[Sale] = field(default_factory=list)
    splits: list[Split] = field(default_factory=list)
    dividends: list[Dividend] = field(default_factory=list)
    cash: list[CashMove] = field(default_factory=list)
    positions: list[PositionSnapshot] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)  # ticker -> instrument name
    isins: dict[str, str] = field(default_factory=dict)  # ticker -> ISIN
    problems: list[str] = field(default_factory=list)  # rows that could not be read
    skipped: dict[str, int] = field(default_factory=dict)

    def skip(self, what: str) -> None:
        self.skipped[what] = self.skipped.get(what, 0) + 1

    @property
    def fees_total(self) -> Decimal:
        return sum((x.fees for x in [*self.lots, *self.sales]), Decimal(0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "broker": self.broker, "source": self.source,
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
            "account_currency": self.account_currency,
            "lots": [x.to_dict() for x in self.lots], "sales": [x.to_dict() for x in self.sales],
            "splits": [x.to_dict() for x in self.splits], "dividends": [x.to_dict() for x in self.dividends],
            "cash": [x.to_dict() for x in self.cash],
            "positions": [{"ticker": p.ticker, "isin": p.isin, "quantity": str(p.quantity),
                           "average_price": str(p.average_price) if p.average_price is not None else None,
                           "currency": p.currency,
                           "value_account": str(p.value_account) if p.value_account is not None else None}
                          for p in self.positions],
            "names": self.names, "isins": self.isins, "problems": self.problems, "skipped": self.skipped,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ImportBatch":
        return cls(
            broker=d["broker"], source=d["source"],
            period_start=date.fromisoformat(d["period_start"]) if d.get("period_start") else None,
            period_end=date.fromisoformat(d["period_end"]) if d.get("period_end") else None,
            account_currency=d.get("account_currency", "EUR"),
            lots=[Lot.from_dict(x) for x in d.get("lots", [])], sales=[Sale.from_dict(x) for x in d.get("sales", [])],
            splits=[Split.from_dict(x) for x in d.get("splits", [])],
            dividends=[Dividend.from_dict(x) for x in d.get("dividends", [])],
            cash=[CashMove.from_dict(x) for x in d.get("cash", [])],
            positions=[PositionSnapshot(p["ticker"], p["isin"], dec(p["quantity"]),
                                        dec(p["average_price"]) if p.get("average_price") else None, p["currency"],
                                        dec(p["value_account"]) if p.get("value_account") else None)
                       for p in d.get("positions", [])],
            names=dict(d.get("names", {})), isins=dict(d.get("isins", {})), problems=list(d.get("problems", [])),
            skipped=dict(d.get("skipped", {})),
        )
