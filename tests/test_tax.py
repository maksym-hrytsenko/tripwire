"""Czech tax module: time test per lot, FIFO, value test, netting, planning, reminders, FX, imports, bot."""

from datetime import date, timedelta
from decimal import Decimal as D

import httpx
import pytest

from conftest import FIXTURES, run
from tripwire.bot.tax_commands import format_reminder, format_reminders
from tripwire.portfolio.service import PortfolioService
from tripwire.private import PrivateStore, generate_key
from tripwire.tax import czech
from tripwire.tax.fx import CnbRates, FxError, parse_cnb_daily
from tripwire.tax.importers import import_csv
from tripwire.tax.models import Lot, Sale, dec
from tripwire.tax.service import TaxService

RATES = {"EUR": D("25"), "USD": D("20"), "CZK": D("1")}


def fx(currency, day):
    return RATES[currency]


def lot(id, day, qty, price, ticker="VUAA", currency="EUR", fees="0"):
    return Lot(id=id, ticker=ticker, acquired=date.fromisoformat(day), quantity=D(qty), price=D(price),
               currency=currency, fees=D(fees))


def sale(id, day, qty, price, ticker="VUAA", currency="EUR", fees="0", lot_ids=None):
    return Sale(id=id, ticker=ticker, sold=date.fromisoformat(day), quantity=D(qty), price=D(price),
                currency=currency, fees=D(fees), lot_ids=lot_ids or [])


# --- the 3-year time test ---------------------------------------------------------------------


@pytest.mark.parametrize("bought, last_taxable, first_free", [
    ("2023-03-15", "2026-03-15", "2026-03-16"),
    ("2024-02-29", "2027-02-28", "2027-03-01"),  # leap day: the period ends on 28 February
    ("2023-12-31", "2026-12-31", "2027-01-01"),
])
def test_time_test_dates(bought, last_taxable, first_free):
    b = date.fromisoformat(bought)
    assert czech.time_test_end(b) == date.fromisoformat(last_taxable)
    assert czech.first_exempt_day(b) == date.fromisoformat(first_free)
    assert not czech.passes_time_test(b, date.fromisoformat(last_taxable))  # "exceeds 3 years": not on the day
    assert czech.passes_time_test(b, date.fromisoformat(first_free))


def test_high_rate_threshold_2026():
    assert czech.high_rate_threshold(2026) == D("1762812")


# --- FIFO ----------------------------------------------------------------------------------------


def test_fifo_consumes_oldest_lots_first_and_splits_them():
    lots = [lot("b", "2024-05-01", "2", "100"), lot("a", "2022-01-10", "1.5", "60")]
    results, open_lots = czech.replay(lots, [sale("s", "2026-02-01", "2", "120")], fx)
    allocs = results[0].allocations
    assert [(a.lot.id, a.quantity, a.exempt_time) for a in allocs] == [("a", D("1.5"), True), ("b", D("0.5"), False)]
    assert allocs[0].cost_czk == D("1.5") * 60 * 25
    assert allocs[1].proceeds_czk == D("0.5") * 120 * 25
    assert [(o.lot.id, o.remaining) for o in open_lots["VUAA"]] == [("b", D("1.5"))]


def test_specific_identification_when_lots_are_named():
    lots = [lot("a", "2022-01-10", "1", "60"), lot("b", "2024-05-01", "1", "100")]
    results, _ = czech.replay(lots, [sale("s", "2026-02-01", "1", "120", lot_ids=["b"])], fx)
    assert results[0].allocations[0].lot.id == "b"


def test_fees_are_shared_between_lots_and_sales_before_purchase_are_unmatched():
    lots = [lot("a", "2025-01-10", "1", "100", fees="2"), lot("b", "2025-02-10", "1", "100")]
    results, _ = czech.replay(lots, [sale("s", "2025-03-01", "2", "110", fees="4"), sale("x", "2025-01-01", "1", "1")], fx)
    by_id = {r.sale.id: r for r in results}
    assert by_id["x"].unmatched == 1  # sold before any purchase: lots are missing
    s = by_id["s"]
    assert [a.fees_czk for a in s.allocations] == [D(2 * 25), D(2 * 25)]
    assert s.allocations[0].gain_czk == (110 - 102) * 25 - 50


# --- the year: value test, netting, notices ---------------------------------------------------------


def test_small_year_is_exempt_by_value_test():
    lots = [lot("a", "2025-01-10", "10", "100")]
    report = czech.year_report(czech.replay(lots, [sale("s", "2026-02-01", "3", "500")], fx)[0], 2026)
    assert report.gross_proceeds_czk == D("37500.00")
    assert report.value_test_passed and report.estimated_tax_czk == 0


def test_gains_and_losses_are_netted_and_taxed_at_15_percent():
    lots = [lot("old", "2020-01-10", "10", "50"), lot("win", "2025-01-10", "10", "100"),
            lot("loss", "2025-02-10", "10", "300", ticker="NVDA")]
    sales = [sale("s1", "2026-06-01", "20", "200"), sale("s2", "2026-06-02", "10", "250", ticker="NVDA")]
    report = czech.year_report(czech.replay(lots, sales, fx)[0], 2026)
    assert not report.value_test_passed
    assert report.exempt_time_proceeds_czk == D("50000.00")  # the 2020 lot passes the time test
    # taxable: +10*(200-100)*25 = 25 000, -10*(300-250)*25 = -12 500  -> base 12 500
    assert report.taxable_base_czk == D("12500.00")
    assert report.estimated_tax_czk == D("1875.00")


def test_value_test_reading_is_configurable():
    lots = [lot("old", "2020-01-10", "40", "10"), lot("new", "2025-06-01", "1", "100")]
    sales = [sale("s", "2026-06-01", "41", "100")]  # 41*100*25 = 102 500 Kč; only 2 500 Kč is the new lot
    results = czech.replay(lots, sales, fx)[0]
    assert not czech.year_report(results, 2026).value_test_passed
    assert czech.year_report(results, 2026, include_exempt_in_value_test=False).value_test_passed


def test_notice_for_exempt_income_above_five_million():
    lots = [lot("old", "2020-01-10", "3000", "10")]
    report = czech.year_report(czech.replay(lots, [sale("s", "2026-06-01", "3000", "100")], fx)[0], 2026)
    assert report.exempt_time_proceeds_czk == D("7500000.00") and report.notice_38v


# --- what if I sell ----------------------------------------------------------------------------


def test_plan_counts_tax_free_units_and_extra_tax():
    lots = [lot("a", "2022-01-10", "2", "50"), lot("b", "2025-06-01", "3", "100")]
    plan = czech.plan_sale(lots, [], "VUAA", D("4"), date(2026, 3, 1), D("2000"), "EUR", fx)
    assert plan.held == 5 and plan.tax_free_now == 2
    assert [(a.lot.id, a.exempt_time) for a in plan.allocations] == [("a", True), ("b", False)]
    # proceeds 4*2000*25 = 200 000 > 100 000; taxable: 2*(2000-100)*25 = 95 000 -> 14 250 Kč
    assert plan.extra_tax_czk == D("14250.00")
    with pytest.raises(ValueError):
        czech.plan_sale(lots, [], "VUAA", D("6"), date(2026, 3, 1), D("1"), "EUR", fx)


def test_plan_that_breaks_the_value_test_taxes_earlier_sales_too():
    lots = [lot("a", "2025-01-10", "10", "100")]
    earlier = [sale("s", "2026-02-01", "3", "1200")]  # 90 000 Kč: exempt on its own
    plan = czech.plan_sale(lots, earlier, "VUAA", D("1"), date(2026, 5, 1), D("1200"), "EUR", fx)
    assert plan.report_before.value_test_passed and not plan.report_after.value_test_passed
    # all four units are now taxable: 4*(1200-100)*25 = 110 000 -> 16 500
    assert plan.extra_tax_czk == D("16500.00")


def test_upcoming_exemptions_and_saved_tax():
    _, open_lots = czech.replay([lot("a", "2023-03-15", "2", "50")], [], fx)
    ups = czech.upcoming_exemptions(open_lots, date(2026, 3, 1), 30, fx, {"VUAA": (D("150"), "EUR")})
    assert ups[0].days_left == 15 and ups[0].exempt_from == date(2026, 3, 16)
    assert ups[0].unrealized_czk == D("5000.00") and ups[0].tax_if_sold_now_czk == D("750.00")


# --- service, reminders, FX --------------------------------------------------------------------------


@pytest.fixture
def service(tmp_path, db):
    rates = CnbRates(db)
    for day in ("2023-03-15", "2026-02-14", "2026-03-09", "2026-03-16", "2023-01-10", "2024-06-03", "2026-02-02",
                "2026-03-14", date.today().isoformat(), (date.today() + timedelta(days=1)).isoformat(),
                (date.today() - timedelta(days=1)).isoformat()):
        db.set_json(f"fx:cnb:{day}", {"EUR": "25", "USD": "20"})
    return TaxService(PrivateStore(tmp_path / "p.enc", generate_key()), rates)


def test_reminders_fire_once_per_stage(service):
    service.add_lot(lot("", "2023-03-15", "2", "50"))
    first = service.due_reminders(date(2026, 2, 14), {"VUAA": (D("150"), "EUR")})
    assert [k for k, _ in first] == ["soon30", "wait"]
    text = format_reminder("wait", first[1][1])
    assert "Очікування вигідніше" in text and "750 Kč" in text
    many = [("wait", first[1][1]), ("wait", first[1][1])]
    assert len(format_reminders(many)) == 1 and "2 лот(и)" in format_reminders(many)[0] and "1 500 Kč" in format_reminders(many)[0]
    service.mark_sent([f"{k}:{u.lot.id}" for k, u in first])
    assert service.due_reminders(date(2026, 2, 14)) == []
    assert [k for k, _ in service.due_reminders(date(2026, 3, 9))] == ["soon7"]
    assert [k for k, _ in service.due_reminders(date(2026, 3, 16))] == ["today"]


def test_sell_more_than_held_is_refused(service):
    service.add_lot(lot("", "2023-03-15", "2", "50"))
    with pytest.raises(ValueError):
        service.add_sale(sale("", "2026-02-14", "3", "10"))


def test_cnb_rates_parse_cache_and_uniform(db):
    rates = parse_cnb_daily((FIXTURES / "cnb_daily.txt").read_text())
    assert rates == {"EUR": D("24.3"), "JPY": D("0.1552"), "USD": D("20.95")}
    cnb = CnbRates(db)
    calls = []

    def handler(request):
        calls.append(request.url.params["date"])
        return httpx.Response(200, text=(FIXTURES / "cnb_daily.txt").read_text())

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await cnb.prefetch(client, {date(2026, 2, 2)})
            await cnb.prefetch(client, {date(2026, 2, 2)})  # cached

    run(go())
    assert calls == ["02.02.2026"]
    assert cnb("EUR", date(2026, 2, 2)) == D("24.3") and cnb("CZK", date(2020, 1, 1)) == 1
    with pytest.raises(FxError):
        cnb("EUR", date(2026, 2, 3))
    uniform = CnbRates(db, method="uniform")
    uniform.set_uniform(2026, "EUR", D("24.65"))
    assert uniform("EUR", date(2026, 7, 1)) == D("24.65")


# --- imports ------------------------------------------------------------------------------------------


def test_trading212_import():
    result = import_csv((FIXTURES / "trading212_export.csv").read_text())
    assert result.broker == "Trading 212"
    assert [(l.ticker, l.quantity, l.currency) for l in result.lots] == [("VUAA", D("1.5"), "EUR"), ("NVDA", D("0.8"), "EUR")]
    nvda = result.lots[1]
    assert nvda.fees == D("0.12") and nvda.price == D("101.5")  # (81.32 - 0.12) / 0.8, in the account currency
    assert nvda.acquired == date(2024, 6, 3)
    s = result.sales[0]
    assert (s.ticker, s.quantity, s.price) == ("VUAA", D("0.5"), D("100"))
    div = result.dividends[0]
    assert (div.gross, div.withheld, div.currency) == (D("0.008"), D("0.0012"), "USD")
    assert result.skipped == {"Deposit": 1, "Interest on cash": 1} and not result.errors
    assert result.names["NVDA"] == "Test Chips"


def test_ibkr_and_generic_imports():
    ibkr = import_csv("Symbol,AssetClass,TradeDate,Quantity,TradePrice,CurrencyPrimary,IBCommission,TransactionID\n"
                      "AAPL,STK,20240315,10,170.5,USD,-1.0,111\nAAPL,STK,20260320,-4,250,USD,-1.0,112\n"
                      "ESZ6,FUT,20260320,1,6000,USD,-2,113\n")
    assert ibkr.lots[0].quantity == 10 and ibkr.lots[0].fees == 1 and ibkr.sales[0].quantity == 4
    assert ibkr.skipped == {"FUT": 1}
    generic = import_csv("date;ticker;side;quantity;price;currency;fees\n2024-03-15;VUAA;buy;1,25;98,40;EUR;0\n")
    assert generic.lots[0].quantity == D("1.25") and generic.lots[0].price == D("98.40")
    with pytest.raises(ValueError):
        import_csv("a,b\n1,2\n")


def test_reimport_does_not_duplicate(service):
    text = (FIXTURES / "trading212_export.csv").read_text()
    first = service.import_text(text, {"VUAA"})
    assert (first.lots_added, first.sales_added, first.dividends_added, first.new_tickers) == (2, 1, 1, ["NVDA"])
    again = service.import_text(text)
    assert (again.lots_added, again.duplicates) == (0, 4)
    report = service.report(2026)
    assert report.value_test_passed  # tiny sale
    assert report.dividends_czk == D("0.16")  # 0.008 USD * 20


def test_dec_parses_broker_formats():
    assert dec("1 234,56") == D("1234.56") and dec("1,234.56") == D("1234.56") and dec("0.0012") == D("0.0012")


# --- bot ------------------------------------------------------------------------------------------------


def test_bot_tax_commands(db, rules, tmp_path, service):
    from test_bot import controller

    bot, tg = controller(db, rules)
    assert "PRIVATE_DATA_KEY" in run(bot.handle_command("/lots")).text
    bot.tax = service
    bot.portfolio = PortfolioService(service.store)
    assert "Лотів ще немає" in run(bot.handle_command("/lots")).text
    reply = run(bot.handle_command("/buy VUAA 2 50 EUR 2023-03-15 Trading 212")).text
    assert "Безподатково з 16.03.2026" in reply
    assert bot.portfolio.portfolio().get("VUAA") is not None  # new ticker joins the portfolio
    lots = run(bot.handle_command("/lots")).text
    assert "<b>VUAA</b>: 2 шт." in lots and "не податкова порада" in lots
    plan = run(bot.handle_command("/whatif VUAA 1 150 EUR")).text
    assert "Якщо продати 1 VUAA" in plan and "FIFO" in plan
    assert "100 000 Kč" in plan or "Додатковий податок" in plan
    assert "⚠️" in run(bot.handle_command("/whatif VUAA 5 150 EUR")).text
    report = run(bot.handle_command("/taxreport 2026")).text
    assert "Продажів не було" in report
    help_text = run(bot.handle_command("/taxhelp")).text
    assert "3 роки" in help_text and "не є податковою порадою" in help_text and "консультантом" in help_text


def test_trading212_csv_split_rows_become_a_split_and_keep_purchase_dates():
    from datetime import date
    from decimal import Decimal as D

    from tripwire.tax import czech
    from tripwire.tax.importers import import_csv, split_ratio

    csv_text = (
        "Action,Time,ISIN,Ticker,Name,No. of shares,Price / share,Currency (Price / share),Exchange rate,Total,"
        "Currency (Total),ID\n"
        "Market buy,2025-01-10 15:00:00,US0000000001,XYZ,Example Corp,2.5,100,USD,1,250,USD,EOF1\n"
        "Stock split close,2026-03-01 07:00:00,US0000000001,XYZ,Example Corp,2.5,100,USD,1,0,USD,\n"
        "Stock split open,2026-03-01 07:00:00,US0000000001,XYZ,Example Corp,10,25,USD,1,0,USD,\n"
    )
    result = import_csv(csv_text)
    assert not result.errors and not result.skipped
    assert [(s.ticker, s.day, s.ratio) for s in result.splits] == [("XYZ", date(2026, 3, 1), D("4"))]
    _, open_lots = czech.replay(result.lots, [], lambda c, d: D(1), result.splits)
    lot = open_lots["XYZ"][0]
    assert lot.remaining == D("10") and lot.lot.acquired == date(2025, 1, 10)
    assert split_ratio(D("3.999998"), D("1")) == D("4") and split_ratio(D("1"), D("10")) == D("0.1")
    assert split_ratio(D("3"), D("2")) == D("1.5")
