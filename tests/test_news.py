"""News on demand: only urgent news are pushed, the rest is archived and browsable with filters,
paging and a cached translation (fake model client, no real API calls)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import raw, run
from tripwire.market.tracker import ReactionTracker
from tripwire.market.prices import ProviderRouter
from tripwire.news.archive import NewsArchive, NewsFilter
from tripwire.news.translate import TranslationUnavailable, Translator, extract_article
from tripwire.pipeline.pipeline import Pipeline

NOW = datetime.now(timezone.utc)


def fill(db, rules, prefs):
    """Scored items: a crypto event (pushed), tariffs and ECB (important), info earnings; one is 30 hours old."""
    from tripwire.crypto.events import CryptoClassifier

    prefs.crypto_urgent_threshold = 75
    pipeline = Pipeline(db, rules, lambda: prefs, crypto=CryptoClassifier.load())
    items = [
        raw("BREAKING: Kraken halts all withdrawals and files for bankruptcy", source="coindesk"),
        raw("National Bank of Ukraine raises key policy rate to 17%, tightens hryvnia FX rules", source="tg_nbu",
            official=True, weight=1.3),
        raw("Monetary policy decisions", "The Governing Council decided to keep the three key ECB interest rates "
            "unchanged.", source="ecb", official=True, weight=1.3),
        raw("Regional furniture retailer beats quarterly earnings estimates", source="mw",
            published=NOW - timedelta(minutes=30)),
    ]
    alerts, decisions = run(pipeline.process(items))
    old = raw("Fed holds rates steady, signals patience", source="fed", official=True, weight=1.4,
              published=NOW - timedelta(minutes=10))
    run(pipeline.process([old]))
    db.execute("UPDATE items SET published_at = ? WHERE title LIKE 'Fed holds%'", ((NOW - timedelta(hours=30)).isoformat(),))
    return alerts, decisions


def test_only_urgent_is_pushed_and_everything_is_archived(db, rules, prefs):
    prefs.min_severity = "important"  # an old setting no longer lowers the automatic level
    alerts, decisions = fill(db, rules, prefs)
    assert [a.severity.key for a in alerts] == ["urgent"]
    assert {d.outcome for d in decisions} == {"alert", "below_threshold"}
    archive = NewsArchive(db)
    rows, total = archive.query(NewsFilter(level="a"), list(rules.topics))
    assert total == 4 and rows[0].published_at >= rows[-1].published_at
    tariff = next(r for r in rows if r.title.startswith("National Bank"))
    assert tariff.severity == "important"  # general news are never urgent
    ecb = next(r for r in rows if r.title == "Monetary policy decisions")
    assert ecb.severity == "important" and ecb.topics and ecb.source == "Ecb"
    assert archive.query(NewsFilter(level="u"), list(rules.topics))[1] == 1
    assert archive.query(NewsFilter(level="a", period="w"), list(rules.topics))[1] == 5  # includes the 30 h old one
    topic = list(rules.topics).index("central_banks")
    assert {r.title for r in archive.query(NewsFilter(level="a", topic=topic), list(rules.topics))[0]} == {
        "Monetary policy decisions", "National Bank of Ukraine raises key policy rate to 17%, tightens hryvnia FX rules"}


def test_impact_filter_and_badges(db, rules, prefs):
    fill(db, rules, prefs)
    ReactionTracker(db, ProviderRouter({}), ["1h"])
    ids = {r["title"]: r["id"] for r in db.query("SELECT id, title FROM items")}
    for item_id, z, status in ((ids["Monetary policy decisions"], 3.1, "ok"),
                               (ids["Regional furniture retailer beats quarterly earnings estimates"], 0.4, "ok")):
        db.execute("INSERT INTO reactions (item_id, event_type, source_id, title, event_time, asset_id, asset_label,"
                   " provider, symbol, measure, win, due_at, status, z) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (item_id, "x", "s", "t", NOW.isoformat(), "SPX", "S&P 500", "y", "^GSPC", "pct", "1h",
                    NOW.isoformat(), status, z))
    archive = NewsArchive(db, windows=("1h",))
    rows, total = archive.query(NewsFilter(level="a", impact=True), list(rules.topics))
    assert total == 1 and rows[0].impact == "yes"
    rows, _ = archive.query(NewsFilter(level="a"), list(rules.topics))
    badges = {r.title: r.impact for r in rows}
    assert badges["Regional furniture retailer beats quarterly earnings estimates"] == "no"


def test_filter_encoding_fits_telegram():
    f = NewsFilter("w", "a", 10, True, True, 125)
    data = f.encode()
    assert len(data.encode()) <= 64 and NewsFilter.decode(data) == f
    assert NewsFilter.decode(f.encode(offset=0, portfolio=False)).portfolio is False
    with pytest.raises(ValueError):
        NewsFilter.decode("nw:x:a:-:-:0")


# --- translation -----------------------------------------------------------------------------------


class FakeClient:
    def __init__(self, text="Заголовок\nТекст перекладу", stop="end_turn"):
        self.requests = []
        self.text, self.stop = text, stop
        self.messages = SimpleNamespace(create=self._create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text)], stop_reason=self.stop,
                               usage=SimpleNamespace(input_tokens=200, output_tokens=100))


def test_translation_request_cache_and_budget(db):
    client = FakeClient()
    tr = Translator(client, db, model="claude-haiku-5-5", daily_budget_usd=0.1)
    out = run(tr.translate("id1", "Fed holds", "The Fed kept rates.", "uk"))
    assert out.startswith("Заголовок")
    request = client.requests[0]
    assert request["model"] == "claude-haiku-5-5" and "Ukrainian" in request["system"]
    assert not {"temperature", "top_p", "top_k"} & set(request)
    assert "The Fed kept rates." in request["messages"][0]["content"]
    run(tr.translate("id1", "Fed holds", "The Fed kept rates.", "uk"))
    assert len(client.requests) == 1  # cached
    run(tr.translate("id1", "Fed holds", "The Fed kept rates.", "cs"))
    assert "Czech" in client.requests[-1]["system"]
    tr.daily_budget_usd = 0.0
    with pytest.raises(TranslationUnavailable, match="бюджет"):
        run(tr.translate("id2", "x", "", "uk"))


def test_translation_refusal_and_article_extraction(db):
    tr = Translator(FakeClient(stop="refusal"), db, model="claude-haiku-5-5", daily_budget_usd=1)
    with pytest.raises(TranslationUnavailable):
        run(tr.translate("id", "x", "", "uk"))
    page = ("<html><nav><p>Menu</p></nav><p>The Federal Reserve kept its benchmark rate unchanged on Wednesday, "
            "citing <b>persistent</b> inflation.</p><p>Cookie</p><p>Officials signalled two cuts later this year, "
            "according to the statement released at 2 p.m.</p></html>")
    text = extract_article(page)
    assert text.startswith("The Federal Reserve kept") and "persistent" in text and "Cookie" not in text


# --- bot ---------------------------------------------------------------------------------------------


def test_bot_news_pages_filters_and_translate(db, rules, prefs):
    from test_bot import OWNER, controller

    fill(db, rules, prefs)
    bot, tg = controller(db, rules)
    bot.news = NewsArchive(db)
    reply = run(bot.handle_command("/news week all"))
    assert "1–5 з 5" in reply.text and "🔴" in reply.text and "🟠" in reply.text
    keyboard = reply.markup()["inline_keyboard"]
    assert [b["text"] for b in keyboard[0]] == ["🌐 1", "🌐 2", "🌐 3", "🌐 4", "🌐 5"]
    assert all(len(b["callback_data"].encode()) <= 64 for row in keyboard for b in row)

    page = bot.handle_callback_data(NewsFilter(level="a").encode())
    assert "з 4" in page.text
    topics = bot.handle_callback_data(NewsFilter(level="a").encode("nt"))
    assert "Виберіть тему" in topics.text and len(topics.keyboard) == len(rules.topics) + 1
    assert "Нічого не знайдено" in run(bot.handle_command("/news today portfolio")).text

    callback = {"update_id": 3, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": keyboard[0][1]["callback_data"],
                                                   "message": {"message_id": 7}}}
    run(bot.handle_update(callback))
    assert "ANTHROPIC_API_KEY" in tg.sent[-1][1]
    bot.translator = Translator(FakeClient(), db, model="claude-haiku-5-5", daily_budget_usd=1)
    run(bot.handle_update(callback))
    assert tg.sent[-1][1].startswith("🌐 <b>Заголовок</b>")
    assert tg.sent[-1][2]["inline_keyboard"][0][0]["callback_data"].startswith("trf:")
    assert "лише 🔴 термінові" in run(bot.handle_command("/level important")).text
    assert "криптоподії" in run(bot.handle_command("/level important")).text
    run(bot.handle_command("/translate cs"))
    assert bot.prefs.current.translate_lang == "cs"
