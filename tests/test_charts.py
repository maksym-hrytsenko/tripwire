"""Charts: data assembly from lots, rendering, TradingView links, targets, subscriptions, bot replies."""

from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from conftest import run
from tripwire.charts.render import ChartData, render
from tripwire.charts.service import ChartService, Subscription, tradingview_url
from tripwire.market.prices import parse_yahoo_daily
from tripwire.portfolio.models import Holding
from tripwire.portfolio.service import PortfolioService
from tripwire.private import PrivateStore, generate_key
from tripwire.tax.fx import CnbRates
from tripwire.tax.models import Lot, Sale, Split
from tripwire.tax.service import TaxService

TODAY = date.today()


def closes(days=250, start_price=100.0, currency="USD"):
    out, p, day = [], start_price, TODAY - timedelta(days=days)
    while day <= TODAY:
        if day.weekday() < 5:
            p *= 1.001
            out.append((day, p))
        day += timedelta(days=1)
    return out, currency


@pytest.fixture
def charts(tmp_path, db):
    store = PrivateStore(tmp_path / "p.enc", generate_key())
    tax = TaxService(store, CnbRates(db))
    portfolio = PortfolioService(store)
    portfolio.add(Holding("VUAG", kind="etf", price_symbol="VUAG.L", name="Test S&P 500"))
    portfolio.add(Holding("AAPL", name="Apple"))
    for i, (ticker, qty, price) in enumerate([("AAPL", "1", "150"), ("AAPL", "1", "250"), ("VUAG", "2", "90")]):
        tax.add_lot(Lot("", ticker, TODAY - timedelta(days=400 - i * 100), D(qty), D(price), "EUR",
                        instrument_price=D(price), instrument_currency="USD" if ticker == "AAPL" else "GBP"))
    calls = []

    async def prices(symbol, range_):
        calls.append((symbol, range_))
        return closes(currency="GBP" if symbol.endswith(".L") else "USD")

    service = ChartService(store, tax, portfolio, prices)
    service.calls = calls
    return service


def test_chart_data_from_lots_with_targets_and_tax_dates(charts):
    charts.set_targets("aapl", [300, 120])
    data, notes = run(charts.chart_data("AAPL", "1y"))
    assert data.quantity == 2 and data.average_price == 200 and data.currency == "USD"
    assert len(data.buys) == 2 and data.targets == [120, 300] and not notes
    assert data.tax_free_dates and all(day > TODAY for day, _ in data.tax_free_dates)
    assert charts.calls[-1] == ("AAPL", "1y")
    png = render(data)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 10_000


def test_currency_mismatch_and_no_position_are_explained(charts):
    async def euro_prices(symbol, range_):
        return closes(currency="EUR")

    charts.prices = euro_prices
    data, notes = run(charts.chart_data("AAPL"))
    assert data.average_price is None and "середню ціну не показано" in notes[0]
    data, notes = run(charts.chart_data("MSFT"))
    assert data.quantity == 0 and "лише ціну" in notes[0]


def test_split_adjusts_average_and_markers(charts):
    charts.tax.store.update("splits", lambda rows: [*rows, Split("s", "VUAG", TODAY - timedelta(days=10), D("2")).to_dict()],
                            default=[])
    data, _ = run(charts.chart_data("VUAG"))
    assert data.quantity == 4 and data.average_price == 45 and data.buys[0].price == 45


def test_summary_and_due(charts):
    charts.tax.add_sale(Sale("", "AAPL", TODAY - timedelta(days=5), D("1"), D("260"), "EUR"))
    rows = run(charts.summary_rows(charts.held_tickers()))
    assert [r[0] for r in rows] == ["AAPL", "VUAG"] and rows[0][1] == 1 and rows[0][3] is not None
    assert not charts.due(datetime(2026, 12, 7, 10, 0), None)
    charts.set_subscription(Subscription("weekly", "09:00", 0, ("AAPL",)))
    assert charts.due(datetime(2026, 12, 7, 10, 0), None)  # a Monday
    assert not charts.due(datetime(2026, 12, 7, 10, 0), "2026-12-07")  # already sent today
    assert not charts.due(datetime(2026, 12, 8, 10, 0), None)
    assert charts.summary_tickers() == ["AAPL"]


def test_tradingview_links_and_daily_parser():
    assert tradingview_url("VUAG", "VUAG.L") == "https://www.tradingview.com/chart/?symbol=LSE:VUAG"
    assert tradingview_url("AAPL", "AAPL") == "https://www.tradingview.com/chart/?symbol=AAPL"
    payload = {"chart": {"result": [{"meta": {"currency": "GBp"}, "timestamp": [1764547200, 1764633600],
                                     "indicators": {"quote": [{"close": [10740.0, 10764.0]}]}}], "error": None}}
    rows, currency = parse_yahoo_daily(payload)
    assert currency == "GBP" and rows[-1][1] == pytest.approx(107.64)


def test_render_without_position():
    data = ChartData("X", "", "USD", closes()[0])
    assert render(data)[:4] == b"\x89PNG"


def test_bot_chart_commands(db, rules, charts):
    from test_bot import controller

    bot, tg = controller(db, rules)
    assert "PRIVATE_DATA_KEY" in run(bot.handle_command("/chart AAPL")).text
    bot.charts = charts
    sent = []

    async def send_photo(chat_id, photo, caption="", *, reply_markup=None, silent=True):
        sent.append((photo[:4], caption, reply_markup))

    tg.send_photo = send_photo
    run(bot.handle_update({"update_id": 1, "message": {"from": {"id": 1001}, "chat": {"id": 1001, "type": "private"},
                                                       "text": "/chart AAPL 6m"}}))
    photo, caption, markup = sent[-1]
    assert photo == b"\x89PNG" and "Середня ціна купівлі: 200.00 USD" in caption
    assert markup["inline_keyboard"][0][0]["url"].endswith("symbol=AAPL")
    assert charts.calls[-1] == ("AAPL", "6mo")
    assert "⚠️" in run(bot.handle_command("/chart AAPL 7w")).text
    run(bot.handle_command("/target AAPL 300, 120"))
    assert charts.targets("AAPL") == [120, 300]
    assert "прибрано" in run(bot.handle_command("/target AAPL clear")).text
    assert "щотижня" in run(bot.handle_command("/chart subscribe weekly пн 09:00 AAPL,VUAG")).text
    assert charts.subscription().tickers == ("AAPL", "VUAG")
    assert "вимкнено" in run(bot.handle_command("/chart off")).text
    summary = run(bot.handle_command("/summary")).text
    assert "AAPL: 2 шт." in summary and "%" in summary


def test_target_crossings_notify_once_per_crossing(charts):
    charts.set_targets("XYZ", [100, 120])
    assert charts.target_crossings("XYZ", 110) == []  # the first check only remembers the sides
    assert charts.target_crossings("XYZ", 112) == []
    assert charts.target_crossings("XYZ", 121.5) == [(120, "up")]
    assert charts.target_crossings("XYZ", 125) == []  # still above: no repeat
    assert charts.target_crossings("XYZ", 95) == [(100, "down"), (120, "down")]
    assert charts.all_targets() == {"XYZ": [100, 120]}
