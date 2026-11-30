"""Positions from the recorded lots: quantity, average purchase price, individual buys.

Average price uses the average-cost method (what brokers show): a buy moves the average, a sale
does not, a split divides it. Prices are in the instrument's own currency (USD for Apple, GBP for
VUAG), so they can be drawn on a price chart. Tax uses FIFO lots instead (tax/czech.py).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ..tax.models import Lot, Sale, Split


@dataclass
class Buy:
    day: date
    quantity: Decimal  # in today's units
    price: Decimal  # per today's unit, instrument currency


@dataclass
class Position:
    ticker: str
    quantity: Decimal = Decimal(0)
    average_price: Decimal = Decimal(0)
    currency: str = ""
    buys: list[Buy] = field(default_factory=list)
    realized_quantity: Decimal = Decimal(0)


def positions(lots: list[Lot], sales: list[Sale], splits: list[Split] | None = None) -> dict[str, Position]:
    events: list[tuple[date, int, object]] = [(s.day, 0, s) for s in splits or []]
    events += [(l.acquired, 1, l) for l in lots] + [(s.sold, 2, s) for s in sales]
    out: dict[str, Position] = defaultdict(lambda: Position(""))
    for _, kind, event in sorted(events, key=lambda e: (e[0], e[1])):
        if kind == 0:
            split: Split = event  # type: ignore[assignment]
            p = out[split.ticker]
            p.quantity *= split.ratio
            if split.ratio:
                p.average_price /= split.ratio
            for b in p.buys:
                b.quantity *= split.ratio
                b.price /= split.ratio
            continue
        item = event
        p = out[item.ticker]  # type: ignore[attr-defined]
        p.ticker = item.ticker  # type: ignore[attr-defined]
        price = item.instrument_price if item.instrument_price is not None else item.price  # type: ignore[attr-defined]
        currency = item.instrument_currency or item.currency  # type: ignore[attr-defined]
        p.currency = p.currency or currency
        if kind == 1:
            lot: Lot = item  # type: ignore[assignment]
            total = p.average_price * p.quantity + price * lot.quantity
            p.quantity += lot.quantity
            p.average_price = total / p.quantity if p.quantity else Decimal(0)
            p.buys.append(Buy(lot.acquired, lot.quantity, price))
        else:
            sale: Sale = item  # type: ignore[assignment]
            p.quantity -= sale.quantity
            p.realized_quantity += sale.quantity
            if p.quantity <= Decimal("0.0000001"):
                p.quantity, p.average_price = Decimal(0), Decimal(0)
    return dict(out)
