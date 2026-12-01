"""Portfolio: encrypted storage, matching news to holdings and ETF constituents, sources, bot, delivery."""

import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from conftest import FIXTURES, ROOT, raw, run
from tripwire.delivery.formatter import format_alert
from tripwire.delivery.notifier import Notifier
from tripwire.models import Severity
from tripwire.pipeline.normalize import normalize
from tripwire.pipeline.pipeline import Pipeline
from tripwire.portfolio.etf import parse_holdings_csv, parse_manual
from tripwire.portfolio.events import classify, kind_from_filing
from tripwire.portfolio.matcher import PortfolioMatcher, clean_company_name, name_variants
from tripwire.portfolio.models import Constituent, Holding, Portfolio
from tripwire.portfolio.service import PortfolioService
from tripwire.private import PrivateStore, PrivateStoreError, generate_key
from tripwire.sources.base import SourceInfo, SourceState
from tripwire.sources.portfolio import PortfolioSource, parse_edgar

INFO = SourceInfo("portfolio", "Портфель", "portfolio", 300, official=True)


def sample_portfolio() -> Portfolio:
    return Portfolio([
        Holding("AAPL", weight=10, name="Apple Inc."),
        Holding("GOOGL", weight=5, name="Alphabet Inc. Class A", aliases=["Google"]),
        Holding("VUAA", kind="etf", weight=40, name="Vanguard S&P 500", constituents=[
            Constituent("MSFT", "MICROSOFT CORP", 6.5), Constituent("AAPL", "APPLE INC", 7.0),
        ]),
    ])


def item(title, summary="", **kw):
    return normalize(raw(title, summary, **kw))


# --- encrypted store ------------------------------------------------------------------


def test_private_store_encrypts_and_rejects_wrong_key(tmp_path):
    path = tmp_path / "private.enc"
    key = generate_key()
    store = PrivateStore(path, key)
    store.set("portfolio", [{"ticker": "AAPL", "weight": 12.5}])
    content = path.read_bytes()
    assert b"AAPL" not in content and b"12.5" not in content
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert PrivateStore(path, key).get("portfolio") == [{"ticker": "AAPL", "weight": 12.5}]
    with pytest.raises(PrivateStoreError):
        PrivateStore(path, generate_key()).get("portfolio")
    with pytest.raises(PrivateStoreError):
        PrivateStore(path, "not-a-key")


def test_private_store_update_is_atomic_copy(tmp_path):
    store = PrivateStore(tmp_path / "p.enc", generate_key())
    value = store.update("lots", lambda lots: [*lots, {"id": 1}], default=[])
    value.append({"id": 99})  # mutating the returned copy does not touch the store
    assert store.get("lots") == [{"id": 1}]


# --- models, seeding and the service ---------------------------------------------------


def test_example_file_seeds_once(tmp_path):
    service = PortfolioService(PrivateStore(tmp_path / "p.enc", generate_key()))
    assert service.seed_from_file(ROOT / "config" / "portfolio.example.toml") == 3
    vuaa = service.portfolio().get("VUAA")
    assert vuaa.kind == "etf" and vuaa.price_symbol == "VUAA.DE" and vuaa.constituents[0].ticker == "AAPL"
    service.remove("AAPL")
    assert service.seed_from_file(ROOT / "config" / "portfolio.example.toml") == 0  # bot edits win
    assert service.portfolio().get("AAPL") is None


def test_holding_validation():
    with pytest.raises(ValueError):
        Holding("bad ticker!").validate()
    with pytest.raises(ValueError):
        Holding("AAPL", weight=150).validate()
    with pytest.raises(ValueError):
        Holding("AAPL", kind="bond").validate()


# --- matching -----------------------------------------------------------------------------


def test_company_names():
    assert clean_company_name("META PLATFORMS INC CLASS A") == "META PLATFORMS"
    assert clean_company_name("Amazon.com, Inc.") == "Amazon"
    assert name_variants("Alphabet Inc. Class A", ["Google"]) == ["Alphabet", "Google"]
    assert name_variants("Meta Platforms, Inc.") == ["Meta Platforms", "Meta"]


def test_matcher_by_tag_cashtag_name_and_constituent():
    matcher = PortfolioMatcher(sample_portfolio)
    filed = item("Quarterly report filed")
    filed.tickers = ("GOOGL",)  # feeds per company tag their items
    assert matcher.match(filed).tickers == ["GOOGL"]
    assert matcher.match(item("Shares of $AAPL jump after results")).tickers == ["AAPL"]
    assert matcher.match(item("Google faces new EU antitrust probe")).kind.id == "regulatory"
    ms = matcher.match(item("Microsoft names new chief financial officer"))
    assert ms.tickers == ["MSFT"] and ms.exposures[0].via == "VUAA"
    assert ms.exposures[0].portfolio_share == pytest.approx(2.6)
    apple = matcher.match(item("Apple raises full-year guidance"))
    assert {e.via for e in apple.exposures} == {"", "VUAA"}
    assert apple.total_share == pytest.approx(12.8)
    assert matcher.match(item("Apple pie prices rise", "an apple a day")) is not None  # capitalised word
    assert matcher.match(item("Farmers expect a big apple harvest")) is None
    assert matcher.match(item("Fed holds rates steady")) is None


def test_portfolio_score_direct_versus_through_fund():
    matcher = PortfolioMatcher(sample_portfolio)
    direct = matcher.match(item("Apple cuts full-year guidance"))
    indirect = matcher.match(item("Microsoft cuts full-year guidance"))
    assert direct.score(40) > indirect.score(40)
    assert indirect.score(40) < 60  # a company inside an ETF is not "urgent" by itself


def test_event_classification_and_filings():
    assert classify("Nvidia beats quarterly revenue estimates")[0].id == "earnings"
    assert classify("Tesla CEO steps down")[0].id == "management"
    assert classify("Board approves 10-for-1 stock split")[0].id == "split"
    assert classify("Apple raises quarterly dividend")[0].id == "dividend"
    assert classify("Morgan Stanley downgrades Adobe, cuts price target")[0].id == "rating"
    kind, escalated = classify("Company suspends dividend unexpectedly")
    assert kind.id == "dividend" and escalated
    assert kind_from_filing("8-K", "Item 2.02: Results Item 9.01: Exhibits") == "earnings"
    assert kind_from_filing("8-K", "Item 5.02: Departure of Directors") == "management"
    assert kind_from_filing("4", "") == "insider"


def test_edgar_feed_parsing():
    items = parse_edgar(INFO, "AAPL", "Apple", (FIXTURES / "edgar_company.atom").read_bytes())
    assert items[0].title == "Apple: 8-K filing, Results of Operations and Financial Condition"
    assert items[0].event_hint == "earnings" and items[0].tickers == ("AAPL",) and items[0].official
    assert items[1].title == "Apple: 4 filing, insider transaction" and items[1].event_hint == "insider"


def test_etf_holdings_csv():
    rows = parse_holdings_csv((FIXTURES / "ishares_holdings.csv").read_text())
    assert [c.ticker for c in rows] == ["NVDA", "AAPL", "MSFT", "META"]  # cash and futures dropped
    assert rows[0].weight == pytest.approx(7.6)
    assert parse_manual("AAPL 7, MSFT Microsoft 6.5")[1].name == "Microsoft"
    with pytest.raises(ValueError):
        parse_manual("AAPL")


# --- sources --------------------------------------------------------------------------------


def test_portfolio_source_polls_each_company():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "sec.gov" in request.url.host:
            return httpx.Response(200, content=(FIXTURES / "edgar_company.atom").read_bytes())
        return httpx.Response(200, content=b"<rss><channel><item><title>Apple hits record</title>"
                                           b"<link>https://example.com/a</link></item></channel></rss>")

    portfolio = Portfolio([Holding("AAPL", name="Apple", cik="0000320193"),
                           Holding("VUAA", kind="etf", constituents=[Constituent("MSFT", "Microsoft", 6.5)])])
    source = PortfolioSource(INFO, lambda: portfolio, pause=0)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await source.fetch(client, SourceState())

    result = run(go())
    assert any("CIK=0000320193" in c for c in calls)
    assert any("s=AAPL" in c for c in calls) and any("s=MSFT" in c for c in calls)
    assert not any("s=VUAA" in c for c in calls)  # funds have no company news feed
    assert {i.tickers for i in result.items} == {("AAPL",), ("MSFT",)}


# --- pipeline and delivery --------------------------------------------------------------------


def test_portfolio_news_push_only_when_urgent(db, rules, prefs):
    pipeline = Pipeline(db, rules, lambda: prefs, portfolio=PortfolioMatcher(sample_portfolio))
    calm = raw("Apple cuts full-year revenue guidance as demand slumps", source="yahoo")
    alerts, decisions = run(pipeline.process([calm]))
    assert alerts == [] and decisions[0].severity == Severity.IMPORTANT  # archived, shown by /news
    row = db.query("SELECT portfolio, event_type, notified_at FROM items")[0]
    assert (row["portfolio"], row["event_type"], row["notified_at"]) == (1, "portfolio:guidance", None)

    shock = raw("Apple unexpectedly suspends dividend and withdraws full-year guidance", source="yahoo")
    alerts, _ = run(pipeline.process([shock]))
    assert alerts == []  # bad news, but no catastrophe: archive only
    catastrophe = raw("Apple files for Chapter 11 bankruptcy protection", source="yahoo")
    alerts, _ = run(pipeline.process([catastrophe]))
    assert len(alerts) == 1 and alerts[0].channel == "portfolio" and alerts[0].severity == Severity.URGENT
    text = format_alert(alerts[0], rules)
    assert "💼 <b>Ваш портфель</b>" in text and "AAPL (пряма позиція 10% портфеля; у VUAA" in text
    assert "🎯 Чому терміново: катастрофа компанії" in text


class Sender:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, *, silent=False, **kw):
        self.sent.append((text, silent))


def test_portfolio_alerts_follow_their_own_quiet_hours(db, rules, prefs, monkeypatch):
    monkeypatch.setattr("tripwire.delivery.notifier.MIN_INTERVAL", 0.0)
    pipeline = Pipeline(db, rules, lambda: prefs, portfolio=PortfolioMatcher(sample_portfolio))
    alerts, _ = run(pipeline.process([raw("Apple files for Chapter 11 bankruptcy protection", source="y")]))
    assert alerts and alerts[0].channel == "portfolio"
    prefs.quiet_enabled = False
    prefs.urgent_in_quiet = "hold"
    prefs.portfolio_quiet_start, prefs.portfolio_quiet_end = "22:00", "08:00"
    # 23:30 Kyiv (summer, UTC+3): general quiet hours are off, the portfolio ones are on.
    clock = lambda: datetime(2026, 7, 1, 20, 30, tzinfo=timezone.utc)  # noqa: E731
    sender = Sender()
    notifier = Notifier(sender, 1, rules, lambda: prefs, db, tz="Europe/Kyiv", clock=clock)
    run(notifier.deliver(alerts))
    assert sender.sent == [] and db.deferred_count() == 1
    notifier._clock = lambda: datetime(2026, 7, 1, 5, 30, tzinfo=timezone.utc) + timedelta(hours=1)
    assert run(notifier.flush_deferred()) == 1


# --- bot ------------------------------------------------------------------------------------------


def test_bot_portfolio_commands(db, rules, tmp_path):
    from test_bot import controller

    bot, _ = controller(db, rules)
    assert "PRIVATE_DATA_KEY" in run(bot.handle_command("/portfolio")).text
    bot.portfolio = PortfolioService(PrivateStore(tmp_path / "p.enc", generate_key()))
    assert "додано" in run(bot.handle_command("/portfolio add vuaa etf 27,3% symbol=VUAA.DE name=Vanguard S&P 500")).text
    assert "додано" in run(bot.handle_command("/portfolio add AAPL 8%")).text
    view = run(bot.handle_command("/portfolio")).text
    assert "VUAA 27.3% Vanguard S&amp;P 500 · ETF, склад невідомий" in view
    run(bot.handle_command("/etf VUAA set AAPL 7, MSFT 6.5"))
    assert "MSFT : 6.50% фонду ≈ 1.77% портфеля" in run(bot.handle_command("/etf VUAA")).text
    run(bot.handle_command("/portfolio weight AAPL 9"))
    assert bot.portfolio.portfolio().get("AAPL").weight == 9
    run(bot.handle_command("/portfolio thresholds 70 35"))
    run(bot.handle_command("/portfolio quiet 21:00-09:00"))
    p = bot.prefs.current
    assert (p.portfolio_urgent_threshold, p.portfolio_important_threshold, p.portfolio_quiet_start) == (70, 35, "21:00")
    run(bot.handle_command("/portfolio remove AAPL"))
    assert bot.portfolio.portfolio().get("AAPL") is None
    assert "⚠️" in run(bot.handle_command("/portfolio add $$$")).text
    assert "⚠️" in run(bot.handle_command("/etf AAPL")).text


def test_etf_holdings_from_xlsx_and_sec_nport():
    import io
    import zipfile

    from tripwire.portfolio.etf import name_key, parse_holdings_rows, parse_nport, read_xlsx

    sheet = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
             '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
             '<row r="3"><c r="A3" t="s"><v>1</v></c><c r="B3" t="s"><v>2</v></c><c r="D3" t="s"><v>3</v></c></row>'
             '<row r="4"><c r="A4" t="inlineStr"><is><t>Example Corp</t></is></c><c r="B4" t="s"><v>4</v></c>'
             '<c r="D4"><v>7.25</v></c></row>'
             '<row r="5"><c r="A5" t="inlineStr"><is><t>Other Inc</t></is></c><c r="B5" t="s"><v>5</v></c>'
             '<c r="D5"><v>3.5</v></c></row></sheetData></worksheet>')
    shared = ('<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              + "".join(f"<si><t>{t}</t></si>" for t in ("Fund: EXAMPLE", "Name", "Ticker", "Weight", "EXC", "OTH"))
              + "</sst>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
        zf.writestr("xl/sharedStrings.xml", shared)
    rows = read_xlsx(buf.getvalue())
    assert ["Name", "Ticker", "", "Weight"] in rows
    assert [(c.ticker, c.weight) for c in parse_holdings_rows(rows)] == [("EXC", 7.25), ("OTH", 3.5)]

    xml = b"""<?xml version="1.0"?><edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><formData><invstOrSecs>
      <invstOrSec><name>Example Corp/The</name><title>EXAMPLE CORP</title><pctVal>6.5</pctVal><assetCat>EC</assetCat></invstOrSec>
      <invstOrSec><name>Treasury Bill</name><title>US TBILL</title><pctVal>2.0</pctVal><assetCat>DBT</assetCat></invstOrSec>
      <invstOrSec><name>Other Holdings Inc</name><title>OTHER HOLDINGS INC</title><pctVal>1.2</pctVal><assetCat>EC</assetCat></invstOrSec>
    </invstOrSecs></formData></edgarSubmission>"""
    tickers = {name_key("EXAMPLE CORP"): "EXC", name_key("Other Holdings, Inc."): "OTH"}
    got = parse_nport(xml, tickers)
    assert [(c.ticker, c.name, c.weight) for c in got] == [("EXC", "Example Corp/The", 6.5),
                                                           ("OTH", "Other Holdings Inc", 1.2)]
