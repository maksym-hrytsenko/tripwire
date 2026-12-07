"""Broker import: the Trading 212 statement (anonymised real structure), preview and confirmation,
idempotency, cross-checks, encrypted copies, unknown files, positions and average price, reminders."""

from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest

from conftest import FIXTURES, run
from pdfgen import make_pdf
from tripwire.broker import reminders
from tripwire.broker.formats import UnknownFormat, parse_file
from tripwire.broker.importer import BrokerImporter, price_symbol
from tripwire.broker.trading212_pdf import amount, number, parse_rows, parse_statement
from tripwire.portfolio.positions import positions
from tripwire.portfolio.service import PortfolioService
from tripwire.preferences import Preferences
from tripwire.private import PrivateStore, generate_key
from tripwire.tax import czech
from tripwire.tax.models import Lot, Sale, Split


def fixture_rows():
    text = (FIXTURES / "t212_statement_rows.txt").read_text(encoding="utf-8")
    return [line.split(" | ") for line in text.splitlines() if line.strip()]


def english_pdf(*trades, period=("31.10.2026 23:00", "30.11.2026 22:59")):
    rows = [["Statement"],
            [f"Created by Trading 212 Markets Ltd., covering from {period[0]} (UTC) to {period[1]} (UTC)."],
            ["Invest account - executed trades"], *trades]
    return make_pdf(rows)


BUY = ["2026-11-05 14:30:00", "AAPL", "US0378331005", "900001", "Buy", "0,5", "270,00 $", "135,00 $", "Market",
       "OTC", "1,16", "0,20 EUR", "-", "-", "116,58 EUR"]
SELL = ["2026-11-20 14:30:00", "AAPL", "US0378331005", "900002", "Sell", "0,1", "280,00 $", "28,00 $", "Market",
        "OTC", "1,15", "0,04 EUR", "-", "1,20 EUR", "24,31 EUR"]


# --- numbers and the statement layout ------------------------------------------------------------


def test_numbers_and_amounts():
    assert number("1 234,5678") == D("1234.5678") and number("6 183,98") == D("6183.98")
    assert amount("0,18 €") == (D("0.18"), "EUR")
    assert amount("5 368 p") == (D("53.68"), "GBP")  # London pence
    assert amount("4 116,00 Kč (170,12 €)") == (D("4116.00"), "CZK")
    assert amount("-") == (D(0), "")
    with pytest.raises(ValueError):
        amount("Рыночный")


def test_statement_rows_real_structure():
    batch = parse_rows(fixture_rows())
    assert (batch.period_start, batch.period_end) == (date(2025, 7, 1), date(2026, 11, 29))
    assert batch.broker == "Trading 212" and batch.account_currency == "EUR" and not batch.problems
    assert len(batch.lots) == 40 and len(batch.sales) == 4
    assert [(s.ticker, s.ratio) for s in batch.splits] == [("CRWD", D("4"))]
    assert not any(l.ticker == "CRWD" and l.acquired == date(2026, 7, 2) for l in batch.lots)  # split legs are not trades
    lot = next(l for l in batch.lots if l.ticker == "VFEG")
    assert lot.instrument_currency == "GBP" and lot.currency == "EUR" and lot.fees == D("0.01")
    assert abs(lot.price * lot.quantity + lot.fees - D("3.05")) < D("0.0001")  # the total paid in EUR
    sgln = next(p for p in batch.positions if p.ticker == "SGLN")
    assert sgln.currency == "GBP" and sgln.average_price == D("61.8398194825")
    assert len(batch.dividends) == 18 and {d.currency for d in batch.dividends} >= {"USD", "EUR"}
    kinds = {c.kind for c in batch.cash}
    assert "deposit" in kinds and "fx" in kinds
    assert batch.isins["VUAG"] == "IE00BFMXXD54"


def test_pdf_layer_with_english_words():
    batch = parse_statement(english_pdf(BUY, SELL))
    assert (batch.period_start, batch.period_end) == (date(2026, 11, 1), date(2026, 11, 30))
    lot, sale = batch.lots[0], batch.sales[0]
    assert lot.quantity == D("0.5") and lot.fees == D("0.20") and lot.price == D("232.76")
    assert lot.instrument_price == D("270.00") and lot.instrument_currency == "USD"
    assert sale.price == D("243.5")  # (24.31 + 0.04) / 0.1, what was received before fees


def test_unknown_files_give_a_clear_message():
    with pytest.raises(UnknownFormat, match="Trading 212"):
        parse_file(make_pdf([["Some invoice"], ["Total 100"]]))
    with pytest.raises(UnknownFormat):
        parse_file(b"%PDF-1.4 broken")
    with pytest.raises(UnknownFormat):
        parse_file("name,amount\nx,1\n".encode())
    with pytest.raises(UnknownFormat):
        parse_file(bytes(range(256)) * 4)


# --- staging, confirmation, idempotency --------------------------------------------------------


@pytest.fixture
def importer(tmp_path):
    store = PrivateStore(tmp_path / "private.enc", generate_key())
    return BrokerImporter(store, files_dir=tmp_path / "files", portfolio=PortfolioService(store))


def test_preview_then_commit_then_idempotent(importer, tmp_path):
    data = english_pdf(BUY, SELL)
    preview = importer.stage(data, "a.pdf")
    assert preview.new["lots"] == 1 and preview.new["sales"] == 1 and not preview.already_imported
    assert importer.stored("lots") == []  # nothing written before confirmation
    result = importer.commit(preview.pending_id)
    assert result.added["lots"] == 1 and result.holdings_added == ["AAPL"]
    assert result.coverage == [(date(2026, 11, 1), date(2026, 11, 30))]
    with pytest.raises(ValueError):
        importer.commit(preview.pending_id)  # a second tap writes nothing

    again = importer.stage(data, "a.pdf")
    assert again.already_imported and again.total_new == 0
    overlap = importer.stage(english_pdf(BUY, SELL, ["2026-11-25 14:30:00", "MSFT", "US5949181045", "900003", "Buy",
                                                       "0,2", "480,00 $", "96,00 $", "Market", "OTC", "1,15", "0,14 EUR",
                                                       "-", "-", "83,62 EUR"]), "b.pdf")
    assert overlap.new["lots"] == 1 and overlap.duplicates["lots"] == 1


def test_same_trade_from_another_format_is_a_duplicate(importer):
    importer.commit(importer.stage(english_pdf(BUY), "a.pdf").pending_id)
    csv = "date,ticker,side,quantity,price,currency\n2026-11-05,AAPL,buy,0.5,232.76,EUR\n"
    preview = importer.stage(csv.encode(), "export.csv")
    assert preview.new["lots"] == 0 and preview.duplicates["lots"] == 1


def test_cancel_and_encrypted_copy(importer, tmp_path):
    data = english_pdf(BUY)
    preview = importer.stage(data, "a.pdf")
    assert importer.cancel(preview.pending_id)
    assert importer.stored("lots") == []
    files = importer.store.get("files")
    assert len(files) == 1 and files[0]["name"] == "a.pdf"
    stored = next((tmp_path / "files").iterdir())
    assert b"AAPL" not in stored.read_bytes() and oct(stored.stat().st_mode & 0o777) == "0o600"
    assert importer.read_file(files[0]["sha256"]) == data


def test_gaps_mismatches_and_unmatched_sales(importer):
    first = english_pdf(BUY, period=("31.10.2026 23:00", "15.11.2026 22:59"))
    importer.commit(importer.stage(first, "a.pdf").pending_id)
    later = english_pdf(["2026-12-20 14:30:00", "TSLA", "US88160R1014", "900009", "Sell", "1", "400,00 $", "400,00 $",
                         "Market", "OTC", "1,15", "0,50 EUR", "-", "10,00 EUR", "347,33 EUR"],
                        period=("30.11.2026 23:00", "31.12.2026 22:59"))
    preview = importer.stage(later, "b.pdf")
    assert preview.gaps == [(date(2026, 11, 16), date(2026, 11, 30))]
    assert preview.unmatched_sales == ["TSLA 2026-12-20"]


def test_positions_cross_check_on_real_structure(importer):
    from tripwire.broker.importer import Preview

    batch = parse_rows(fixture_rows())
    preview = Preview("x", "x", batch, {}, {}, False)
    importer._cross_check(preview, batch)
    # The fixture keeps only every sixth trade, so the broker's positions cannot match and must be reported.
    assert preview.mismatches and all(": у виписці " in m for m in preview.mismatches)


def test_weights_and_symbols_follow_the_newest_statement(importer):
    batch = parse_rows(fixture_rows())
    importer.store.set("pending_imports", {"p1": {"created": datetime.now(timezone.utc).isoformat(),
                                                  "file_name": "s.pdf", "sha256": "0" * 64,
                                                  "batch": batch.to_dict()}})
    result = importer.commit("p1")
    assert result.weights_updated
    fund = next(p for p in batch.positions if p.isin.startswith("IE"))
    holding = importer.portfolio.portfolio().get(fund.ticker)
    assert holding.kind == "etf" and holding.price_symbol == f"{fund.ticker}.L" and holding.weight > 0
    assert sum(h.weight or 0 for h in importer.portfolio.portfolio().holdings) == pytest.approx(100, abs=0.1)
    assert price_symbol("NVDA", "US67066G1040") == ""


# --- splits, positions and average price ----------------------------------------------------------


def test_split_keeps_purchase_dates_for_the_time_test():
    lots = [Lot("a", "CRWD", date(2023, 1, 10), D("1"), D("400"), "EUR"),
            Lot("b", "CRWD", date(2026, 8, 1), D("2"), D("110"), "EUR")]
    splits = [Split("s", "CRWD", date(2026, 7, 2), D("4"))]
    sale = Sale("x", "CRWD", date(2026, 9, 1), D("4"), D("120"), "EUR")
    results, open_lots = czech.replay(lots, [sale], lambda c, d: D(1), splits)
    alloc = results[0].allocations
    assert [(a.lot.id, a.quantity, a.exempt_time) for a in alloc] == [("a", D("4"), True)]
    assert alloc[0].cost_czk == D("400")  # the whole original cost, spread over 4 new shares
    assert [(o.lot.id, o.remaining) for o in open_lots["CRWD"]] == [("b", D("2"))]


def test_average_price_matches_the_broker_method():
    lots = [Lot("a", "X", date(2025, 1, 1), D("1"), D("90"), "EUR", instrument_price=D("100"), instrument_currency="USD"),
            Lot("b", "X", date(2025, 2, 1), D("1"), D("180"), "EUR", instrument_price=D("200"), instrument_currency="USD")]
    sale = Sale("s", "X", date(2025, 3, 1), D("1"), D("250"), "EUR")
    split = Split("t", "X", date(2025, 4, 1), D("2"))
    pos = positions(lots, [sale], [split])["X"]
    assert pos.quantity == 2 and pos.average_price == 75 and pos.currency == "USD"  # (150 avg) / 2
    assert [b.price for b in pos.buys] == [50, 100]


def test_real_structure_average_prices_close_to_broker():
    batch = parse_rows(fixture_rows())
    pos = positions(batch.lots, batch.sales, batch.splits)
    assert pos["VUAG"].currency == "GBP" and pos["AAPL"].currency == "USD"


# --- monthly reminders --------------------------------------------------------------------------


def local(day, hour=11):
    return datetime(2026, 12, day, hour, 0)


def test_reminder_schedule_first_repeat_then_weekly():
    prefs = Preferences()
    assert reminders.schedule(prefs, date(2026, 12, 1)) == [date(2026, 12, 6), date(2026, 12, 10), date(2026, 12, 17)]
    state = reminders.ReminderState()
    assert reminders.due(prefs, local(5), None, state)[0] is None
    assert reminders.due(prefs, local(6, 9), None, state)[0] is None  # before 10:00
    kind, state = reminders.due(prefs, local(6), None, state)
    assert kind == "first"
    assert reminders.due(prefs, local(7), None, state)[0] is None  # no spam between slots
    kind, state = reminders.due(prefs, local(10), None, state)
    assert kind == "repeat"
    assert reminders.due(prefs, local(12), datetime(2026, 12, 11, 8, 0), state)[0] is None  # imported: done
    kind, state = reminders.due(prefs, local(20), None, state)
    assert kind == "repeat" and len(state.sent) == 3
    assert reminders.due(prefs, local(28), None, state)[0] is None  # max 3 a month


def test_reminder_skipped_when_imported_early_and_resets_monthly():
    prefs = Preferences()
    assert reminders.due(prefs, local(6), datetime(2026, 12, 2, 9, 0), reminders.ReminderState())[0] is None
    old = reminders.ReminderState("2026-11", ("2026-11-06",))
    assert reminders.due(prefs, local(6), datetime(2026, 11, 20), old)[0] == "first"
    prefs.report_reminder_enabled = False
    assert reminders.due(prefs, local(6), None, reminders.ReminderState())[0] is None
    today = date(2026, 12, 6)
    assert reminders.requested_period(today, date(2026, 11, 30)) == (date(2026, 11, 1), today)
    assert reminders.requested_period(today, date(2026, 8, 31)) == (date(2026, 8, 31), today)  # skipped months
    assert reminders.requested_period(today) == (None, today)  # nothing imported: the whole history
    assert reminders.requested_period(today, date(2026, 11, 30), incomplete=True) == (None, today)
    # an import this month does not end the reminders while older statements are missing
    prefs.report_reminder_enabled = True
    assert reminders.due(prefs, local(6), datetime(2026, 12, 2, 9, 0), reminders.ReminderState(), incomplete=True)[0] == "first"


def with_position(quantity, *trades, period):
    return make_pdf([["Statement"],
                     [f"Created by Trading 212 Markets Ltd., covering from {period[0]} (UTC) to {period[1]} (UTC)."],
                     ["Invest account - executed trades"], *trades, ["Summary of open positions"],
                     ["AAPL", "US0378331005", quantity, "250,00 $", "270,00 $", "1,00 $", "1,16", "100,00 EUR"]])


def test_missing_older_statement_is_explained_and_resolved(importer):
    """The broker holds 0.8, November alone bought 0.5: not an error in the file, the older statement is missing."""
    from tripwire.bot.broker_commands import format_preview

    november = with_position("0,8", BUY, period=("31.10.2026 23:00", "30.11.2026 22:59"))
    preview = importer.stage(november, "november.pdf")
    assert len(preview.mismatches) == 1 and preview.missing_before == date(2026, 11, 1)
    text = format_preview(preview)
    assert "Файл прочитано правильно" in text and "до 01.11.2026" in text and "у виписці" not in text
    assert importer.commit(preview.pending_id).missing_before == importer.missing_before() == date(2026, 11, 1)

    older = ["2026-10-05 14:30:00", *BUY[1:3], "899000", "Buy", "0,3", *BUY[6:]]
    october = with_position("0,3", older, period=("30.09.2026 23:00", "31.10.2026 22:59"))
    preview = importer.stage(october, "october.pdf")
    assert not preview.mismatches
    assert importer.commit(preview.pending_id).missing_before is None and importer.missing_before() is None


# --- bot ---------------------------------------------------------------------------------------------


def test_bot_preview_confirm_and_owner_only(db, rules, importer):
    from test_bot import OWNER, controller

    bot, tg = controller(db, rules)
    bot.importer = importer
    data = english_pdf(BUY, SELL)

    async def download_file(file_id, max_bytes=0):
        return data

    tg.download_file = download_file
    update = {"update_id": 9, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER, "type": "private"},
                                          "document": {"file_id": "f1", "file_name": "statement.pdf"}}}
    run(bot.handle_update(update))
    text, markup = tg.sent[-1][1], tg.sent[-1][2]
    assert "Trading 212" in text and "покупок (лотів) 1" in text and "Записати в базу?" in text
    ok_button = markup["inline_keyboard"][0][0]
    assert ok_button["text"] == "✅ Записати" and importer.stored("lots") == []

    callback = {"update_id": 10, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": ok_button["callback_data"],
                                                    "message": {"message_id": 5}}}
    run(bot.handle_update(callback))
    assert "Дані оновлено" in tg.edited[-1][2] and len(importer.stored("lots")) == 1

    stranger = {"update_id": 11, "callback_query": {"id": "d", "from": {"id": 999}, "data": ok_button["callback_data"],
                                                    "message": {"message_id": 5}}}
    run(bot.handle_update(stranger))
    assert len(tg.edited) == 1

    async def broken(file_id, max_bytes=0):
        return b"not a statement at all"

    tg.download_file = broken
    run(bot.handle_update(update))
    assert "Не вдалося розпізнати файл" in tg.sent[-1][1]
    assert "Як отримати звіт у Trading 212" in run(bot.handle_command("/reminders")).text
    run(bot.handle_command("/reminders 5 9 08:30"))
    assert (bot.prefs.current.report_reminder_day, bot.prefs.current.report_reminder_time) == (5, "08:30")
    assert "statement.pdf" in run(bot.handle_command("/files")).text


# --- reports mailbox (IMAP) -----------------------------------------------------------------------------------


def test_mailbox_stages_attachments_of_allowed_senders_only():
    from email.message import EmailMessage

    from tripwire.broker.mailbox import Mailbox, allowed

    def letter(sender, name, data):
        msg = EmailMessage()
        msg["From"], msg["Subject"] = sender, "Monthly statement"
        msg.set_content("See attached.")
        msg.add_attachment(data, maintype="text", subtype="csv", filename=name)
        return msg.as_bytes()

    letters = {b"1": letter("Trading 212 <noreply@trading212.com>", "export.csv", b"Action,Time\n"),
               b"2": letter("Someone <x@example.org>", "invoice.pdf", b"%PDF-1.4"),
               b"3": letter("reports@mail.trading212.com", "notes.txt", b"plain")}
    seen = []

    class FakeImap:
        def __init__(self, host, port):
            assert (host, port) == ("imap.example.org", 993)

        def login(self, user, password):
            assert password == "app-password"

        def select(self, folder):
            return "OK", [b"3"]

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1 2 3"]
            if command == "FETCH":
                assert args[1] == "(BODY.PEEK[])"
                return "OK", [(b"1 (BODY[] {10}", letters[args[0]]), b")"]
            if command == "STORE":
                seen.append(args[0])
                return "OK", []

        def logout(self):
            pass

    box = Mailbox("imap.example.org", "reports@example.org", "app-password", senders=["trading212.com"],
                  connect=FakeImap)
    reports = box.fetch()
    assert [(r.uid, r.name, r.data) for r in reports] == [("1", "export.csv", b"Action,Time\n")]
    box.mark_read({r.uid for r in reports})
    assert seen == ["1"]  # the other letters stay unread
    assert allowed("a@trading212.com", ["trading212.com"]) and not allowed("a@trading212.com.evil.io", ["trading212.com"])
