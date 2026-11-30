"""Tax lots, sales and dividends. Decimal everywhere: fractional shares and money must not drift."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any


def dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    text = str(value).strip().replace(" ", "").replace(" ", "")
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    return Decimal(text.replace(",", "")) if text else Decimal(0)


@dataclass
class Lot:
    """One purchase. The 3-year time test runs separately for each lot."""

    id: str
    ticker: str
    acquired: date
    quantity: Decimal
    price: Decimal  # per unit, in `currency`, without fees
    currency: str
    fees: Decimal = Decimal(0)  # in `currency`
    broker: str = ""
    isin: str = ""
    ref: str = ""  # broker's transaction id, prevents double import
    fx_czk: Decimal | None = None  # CZK per 1 unit of currency, if fixed by hand

    @property
    def cost(self) -> Decimal:
        return self.quantity * self.price + self.fees

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "ticker": self.ticker, "acquired": self.acquired.isoformat(),
            "quantity": str(self.quantity), "price": str(self.price), "currency": self.currency,
            "fees": str(self.fees), "broker": self.broker, "isin": self.isin, "ref": self.ref,
            "fx_czk": str(self.fx_czk) if self.fx_czk is not None else None,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Lot":
        return cls(
            id=d["id"], ticker=d["ticker"], acquired=date.fromisoformat(d["acquired"]), quantity=dec(d["quantity"]),
            price=dec(d["price"]), currency=d["currency"], fees=dec(d.get("fees", 0)), broker=d.get("broker", ""),
            isin=d.get("isin", ""), ref=d.get("ref", ""),
            fx_czk=dec(d["fx_czk"]) if d.get("fx_czk") not in (None, "") else None,
        )


@dataclass
class Sale:
    id: str
    ticker: str
    sold: date
    quantity: Decimal
    price: Decimal
    currency: str
    fees: Decimal = Decimal(0)
    broker: str = ""
    isin: str = ""
    ref: str = ""
    fx_czk: Decimal | None = None
    lot_ids: list[str] = field(default_factory=list)  # specific identification; empty = FIFO

    @property
    def proceeds(self) -> Decimal:
        return self.quantity * self.price

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "ticker": self.ticker, "sold": self.sold.isoformat(), "quantity": str(self.quantity),
            "price": str(self.price), "currency": self.currency, "fees": str(self.fees), "broker": self.broker,
            "isin": self.isin, "ref": self.ref, "fx_czk": str(self.fx_czk) if self.fx_czk is not None else None,
            "lot_ids": self.lot_ids,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Sale":
        return cls(
            id=d["id"], ticker=d["ticker"], sold=date.fromisoformat(d["sold"]), quantity=dec(d["quantity"]),
            price=dec(d["price"]), currency=d["currency"], fees=dec(d.get("fees", 0)), broker=d.get("broker", ""),
            isin=d.get("isin", ""), ref=d.get("ref", ""),
            fx_czk=dec(d["fx_czk"]) if d.get("fx_czk") not in (None, "") else None,
            lot_ids=list(d.get("lot_ids", [])),
        )


@dataclass
class Dividend:
    id: str
    ticker: str
    paid: date
    gross: Decimal  # before withholding, in currency
    withheld: Decimal
    currency: str
    broker: str = ""
    ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ticker": self.ticker, "paid": self.paid.isoformat(), "gross": str(self.gross),
                "withheld": str(self.withheld), "currency": self.currency, "broker": self.broker, "ref": self.ref}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Dividend":
        return cls(id=d["id"], ticker=d["ticker"], paid=date.fromisoformat(d["paid"]), gross=dec(d["gross"]),
                   withheld=dec(d.get("withheld", 0)), currency=d["currency"], broker=d.get("broker", ""),
                   ref=d.get("ref", ""))
