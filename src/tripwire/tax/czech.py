"""Czech rules for an individual selling securities (zákon č. 586/1992 Sb., znění 01.08.2026).

Reference, not tax advice. Sources and interpretation notes: docs/TAX_CZ.md.

- § 4 odst. 1 písm. u): income from selling a security is exempt when the time between acquiring
  and selling it *exceeds* 3 years ("přesáhne-li doba … 3 let"); checked for every lot separately.
  Not for securities that are or were business assets (until 3 years after the business ended).
- § 4 odst. 1 písm. t): exempt when all sale proceeds from securities in the year do not exceed
  100 000 Kč. Whether time-test-exempt sales count toward the 100 000 is not stated in the law;
  the conservative reading (they count) is the default here.
- The 40 mil. Kč yearly cap on the time-test exemption applied to securities in 2025 only; from
  2026 it remains for crypto-assets (§ 4 odst. 3).
- § 10: taxable gains and losses from securities sold in the same year are netted.
- § 16: 15 % up to 36 × average wage of the whole tax base (2026: 1 762 812 Kč), 23 % above.
- § 38 odst. 1 b): foreign currency at the CNB rate of the day, or the uniform yearly rate.
- § 38v: exempt income above 5 000 000 Kč must be reported by the filing deadline (fine up to 15 %).
- Which lots a sale consumes: the law sets no order; FIFO is the common practice and the default.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable

from .models import Dividend, Lot, Sale, Split

TIME_TEST_YEARS = 3
VALUE_TEST_LIMIT = Decimal(100_000)
NOTICE_LIMIT = Decimal(5_000_000)
RATE_BASIC = Decimal("0.15")
RATE_HIGH = Decimal("0.23")
AVERAGE_WAGE = {2025: Decimal(46_557), 2026: Decimal(48_967)}  # § 21g, for the 23 % threshold
CZK = Decimal("0.01")

FxRate = Callable[[str, date], Decimal]  # CZK per 1 unit of currency on a day


def add_years(day: date, years: int) -> date:
    """Same calendar day `years` later; 29 February falls on 28 February (§ 605 občanského zákoníku)."""
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def time_test_end(acquired: date) -> date:
    """Last day of the 3-year period; a sale on the following day passes the test."""
    return add_years(acquired, TIME_TEST_YEARS)


def first_exempt_day(acquired: date) -> date:
    return time_test_end(acquired) + timedelta(days=1)


def passes_time_test(acquired: date, sold: date) -> bool:
    return sold > time_test_end(acquired)


def high_rate_threshold(year: int) -> Decimal:
    wage = AVERAGE_WAGE.get(year) or AVERAGE_WAGE[max(AVERAGE_WAGE)]
    return 36 * wage


def czk(value: Decimal) -> Decimal:
    return value.quantize(CZK, rounding=ROUND_HALF_UP)


def to_czk(amount: Decimal, currency: str, day: date, fx: FxRate, fixed: Decimal | None = None) -> Decimal:
    if currency.upper() == "CZK":
        return amount
    return amount * (fixed if fixed is not None else fx(currency.upper(), day))


# --- matching sales to lots ------------------------------------------------------------------


@dataclass
class OpenLot:
    lot: Lot
    remaining: Decimal  # in today's units (after splits)
    scale: Decimal = Decimal(1)  # units now per unit bought (splits since the purchase)

    @property
    def unit_cost(self) -> Decimal:
        """Cost of one current unit in the lot currency."""
        return self.lot.cost / (self.lot.quantity * self.scale)

    def exempt_on(self, day: date) -> bool:
        return passes_time_test(self.lot.acquired, day)


@dataclass
class Allocation:
    lot: Lot
    quantity: Decimal
    exempt_time: bool
    cost_czk: Decimal  # share of the lot's purchase price and fees
    proceeds_czk: Decimal  # share of the sale price
    fees_czk: Decimal  # share of the sale fees

    @property
    def gain_czk(self) -> Decimal:
        return self.proceeds_czk - self.cost_czk - self.fees_czk


@dataclass
class SaleResult:
    sale: Sale
    allocations: list[Allocation] = field(default_factory=list)
    unmatched: Decimal = Decimal(0)  # sold more than the recorded lots: lots are missing

    @property
    def proceeds_czk(self) -> Decimal:
        return sum((a.proceeds_czk for a in self.allocations), Decimal(0))


def replay(lots: list[Lot], sales: list[Sale], fx: FxRate, splits: list[Split] | None = None
           ) -> tuple[list[SaleResult], dict[str, list[OpenLot]]]:
    """Apply splits and sales in date order (FIFO, or the lots a sale names) and return what is still held.

    A split on the same day as a sale is applied first (brokers apply them before the session opens).
    """
    open_lots: dict[str, list[OpenLot]] = defaultdict(list)
    for lot in sorted(lots, key=lambda l: (l.acquired, l.id)):
        open_lots[lot.ticker].append(OpenLot(lot, lot.quantity))
    events: list[tuple[date, int, str, object]] = [(s.day, 0, s.id, s) for s in splits or []]
    events += [(s.sold, 1, s.id, s) for s in sales]
    results = []
    for day, kind, _, event in sorted(events, key=lambda e: e[:3]):
        if kind == 0:
            split: Split = event  # type: ignore[assignment]
            for o in open_lots[split.ticker]:
                if o.lot.acquired < split.day and o.remaining > 0:
                    o.remaining *= split.ratio
                    o.scale *= split.ratio
            continue
        sale: Sale = event  # type: ignore[assignment]
        candidates = [o for o in open_lots[sale.ticker] if o.remaining > 0 and o.lot.acquired <= sale.sold]
        if sale.lot_ids:
            order = {lot_id: i for i, lot_id in enumerate(sale.lot_ids)}
            candidates = sorted((o for o in candidates if o.lot.id in order), key=lambda o: order[o.lot.id])
        results.append(_consume(sale, candidates, fx))
    return results, {t: [o for o in lots_ if o.remaining > 0] for t, lots_ in open_lots.items()}


def _consume(sale: Sale, candidates: list[OpenLot], fx: FxRate) -> SaleResult:
    result = SaleResult(sale)
    left = sale.quantity
    price_czk = to_czk(sale.price, sale.currency, sale.sold, fx, sale.fx_czk)
    fees_czk = to_czk(sale.fees, sale.currency, sale.sold, fx, sale.fx_czk)
    for o in candidates:
        if left <= 0:
            break
        take = min(left, o.remaining)
        unit_cost_czk = to_czk(o.unit_cost, o.lot.currency, o.lot.acquired, fx, o.lot.fx_czk)
        result.allocations.append(Allocation(
            lot=o.lot,
            quantity=take,
            exempt_time=o.exempt_on(sale.sold),
            cost_czk=unit_cost_czk * take,
            proceeds_czk=price_czk * take,
            fees_czk=fees_czk * take / sale.quantity,
        ))
        o.remaining -= take
        left -= take
    result.unmatched = max(Decimal(0), left)
    return result


# --- the year ------------------------------------------------------------------------------------


@dataclass
class YearReport:
    year: int
    results: list[SaleResult]
    gross_proceeds_czk: Decimal
    value_test_passed: bool
    exempt_time_proceeds_czk: Decimal
    taxable_proceeds_czk: Decimal
    taxable_expenses_czk: Decimal
    taxable_base_czk: Decimal  # gains minus losses of taxable sales, not below 0
    rate: Decimal
    estimated_tax_czk: Decimal
    notice_38v: bool  # exempt income above 5 mil. Kč: report it by the filing deadline
    dividends_czk: Decimal = Decimal(0)
    dividends_withheld_czk: Decimal = Decimal(0)
    unmatched: list[SaleResult] = field(default_factory=list)


def year_report(results: list[SaleResult], year: int, *, rate: Decimal = RATE_BASIC,
                include_exempt_in_value_test: bool = True, dividends: list[Dividend] | None = None,
                fx: FxRate | None = None) -> YearReport:
    in_year = [r for r in results if r.sale.sold.year == year]
    allocations = [a for r in in_year for a in r.allocations]
    gross = sum((a.proceeds_czk for a in allocations), Decimal(0))
    counted = gross if include_exempt_in_value_test else sum(
        (a.proceeds_czk for a in allocations if not a.exempt_time), Decimal(0))
    value_test = counted <= VALUE_TEST_LIMIT
    taxable = [] if value_test else [a for a in allocations if not a.exempt_time]
    exempt_time = sum((a.proceeds_czk for a in allocations if a.exempt_time), Decimal(0))
    proceeds = sum((a.proceeds_czk for a in taxable), Decimal(0))
    expenses = sum((a.cost_czk + a.fees_czk for a in taxable), Decimal(0))
    base = max(Decimal(0), proceeds - expenses)
    exempt_total = gross if value_test else exempt_time
    per_sale_exempt = [sum((a.proceeds_czk for a in r.allocations if value_test or a.exempt_time), Decimal(0))
                       for r in in_year]
    div_gross = div_withheld = Decimal(0)
    if dividends and fx is not None:
        for d in dividends:
            if d.paid.year == year:
                div_gross += to_czk(d.gross, d.currency, d.paid, fx)
                div_withheld += to_czk(d.withheld, d.currency, d.paid, fx)
    return YearReport(
        year=year, results=in_year, gross_proceeds_czk=czk(gross), value_test_passed=value_test,
        exempt_time_proceeds_czk=czk(exempt_time), taxable_proceeds_czk=czk(proceeds),
        taxable_expenses_czk=czk(expenses), taxable_base_czk=czk(base), rate=rate,
        estimated_tax_czk=czk(base * rate),
        notice_38v=exempt_total > NOTICE_LIMIT or any(x > NOTICE_LIMIT for x in per_sale_exempt),
        dividends_czk=czk(div_gross), dividends_withheld_czk=czk(div_withheld),
        unmatched=[r for r in in_year if r.unmatched > 0],
    )


# --- planning ------------------------------------------------------------------------------------


@dataclass
class SalePlan:
    ticker: str
    quantity: Decimal
    day: date
    held: Decimal
    tax_free_now: Decimal  # how many units FIFO can sell today without failing the time test
    allocations: list[Allocation]
    report_before: YearReport
    report_after: YearReport

    @property
    def extra_tax_czk(self) -> Decimal:
        return self.report_after.estimated_tax_czk - self.report_before.estimated_tax_czk


def tax_free_quantity(open_lots: list[OpenLot], day: date) -> Decimal:
    return sum((o.remaining for o in open_lots if o.exempt_on(day)), Decimal(0))


def plan_sale(lots: list[Lot], sales: list[Sale], ticker: str, quantity: Decimal, day: date, price: Decimal,
              currency: str, fx: FxRate, *, rate: Decimal = RATE_BASIC,
              include_exempt_in_value_test: bool = True, splits: list[Split] | None = None) -> SalePlan:
    """What happens if `quantity` units are sold on `day` at `price`: lots used, extra tax this year."""
    results, open_lots = replay(lots, sales, fx, splits)
    held_lots = open_lots.get(ticker, [])
    held = sum((o.remaining for o in held_lots), Decimal(0))
    if quantity > held:
        raise ValueError(f"у вас {held.normalize()} шт. {ticker}, а продаж {quantity.normalize()}")
    hypothetical = Sale(id="plan", ticker=ticker, sold=day, quantity=quantity, price=price, currency=currency)
    after_results, _ = replay(lots, [*sales, hypothetical], fx, splits)
    planned = next(r for r in after_results if r.sale.id == "plan")
    kwargs = {"rate": rate, "include_exempt_in_value_test": include_exempt_in_value_test}
    return SalePlan(
        ticker=ticker, quantity=quantity, day=day, held=held, tax_free_now=tax_free_quantity(held_lots, day),
        allocations=planned.allocations,
        report_before=year_report(results, day.year, **kwargs),
        report_after=year_report(after_results, day.year, **kwargs),
    )


@dataclass
class Upcoming:
    lot: Lot
    remaining: Decimal
    exempt_from: date
    days_left: int
    unrealized_czk: Decimal | None = None  # at the given price
    tax_if_sold_now_czk: Decimal | None = None


def upcoming_exemptions(open_lots: dict[str, list[OpenLot]], today: date, horizon_days: int, fx: FxRate,
                        prices: dict[str, tuple[Decimal, str]] | None = None,
                        rate: Decimal = RATE_BASIC) -> list[Upcoming]:
    """Lots that pass the time test within `horizon_days`, with the tax that waiting would save."""
    out = []
    for ticker, lots in open_lots.items():
        for o in lots:
            start = first_exempt_day(o.lot.acquired)
            days = (start - today).days
            if not 0 <= days <= horizon_days:
                continue
            item = Upcoming(o.lot, o.remaining, start, days)
            if prices and ticker in prices:
                price, currency = prices[ticker]
                value = to_czk(price * o.remaining, currency, today, fx)
                cost = to_czk(o.unit_cost, o.lot.currency, o.lot.acquired, fx, o.lot.fx_czk) * o.remaining
                item.unrealized_czk = czk(value - cost)
                item.tax_if_sold_now_czk = czk(max(Decimal(0), value - cost) * rate)
            out.append(item)
    return sorted(out, key=lambda u: u.exempt_from)
