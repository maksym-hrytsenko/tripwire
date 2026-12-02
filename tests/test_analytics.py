"""Analytics page: access, candles, move detection, news and filter decisions, the API and the bot's links."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import random
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode

from conftest import run
from analytics.detect import MinuteSeries, crypto_events, nvda_events
from analytics.live import Headline, attribute_event, bot_decision, bot_headlines
from analytics.server import Access, Api, make_handler, pick_resolution
from analytics.store import DAY, HOUR, MINUTE, WEEK, AnalyticsStore, aggregate, bucket
from tripwire.bot.handlers import BotController, Reply
from tripwire.delivery.notifier import Notifier
from tripwire.bot.handlers import sample_alerts
from tripwire.monitoring.metrics import Metrics
from tripwire.storage import PreferencesStore
from tripwire.urgent.filter import UrgentFilter
from tripwire.webapp import REVOKED_KEY, page_url, sign_link, verify_init_data, verify_link

TOKEN = "123456:TEST-not-a-real-token"
OWNER = 1001
UTC = timezone.utc
T0 = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())


# --- access -----------------------------------------------------------------------------------------------------


def init_data(user_id: int, auth_date: int, token: str = TOKEN) -> str:
    fields = {"auth_date": str(auth_date), "query_id": "AAE1", "user": json.dumps({"id": user_id, "first_name": "A"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_link_token_is_personal_expiring_and_revocable():
    token = sign_link(TOKEN, OWNER, now=T0)
    assert verify_link(token, TOKEN, OWNER, now=T0 + 10)
    assert not verify_link(token, TOKEN, OWNER + 1, now=T0 + 10)  # someone else's id
    assert not verify_link(token, "999:other-bot", OWNER, now=T0 + 10)  # another bot's key
    assert not verify_link(token, TOKEN, OWNER, now=T0 + 31 * DAY)  # expired after 30 days
    assert not verify_link(token, TOKEN, OWNER, now=T0 + 10, revoked_before=T0 + 5)  # /analytics revoke
    tampered = token.rsplit(".", 1)[0] + ".AAAA"
    assert not verify_link(tampered, TOKEN, OWNER, now=T0 + 10)
    longer = token.split(".")
    longer[2] = str(int(longer[2]) + 10 * DAY)  # extending the expiry breaks the signature
    assert not verify_link(".".join(longer), TOKEN, OWNER, now=T0 + 10)
    assert not verify_link("garbage", TOKEN, OWNER, now=T0)


def test_telegram_init_data_only_for_the_owner():
    assert verify_init_data(init_data(OWNER, T0), TOKEN, OWNER, now=T0 + 60)
    assert not verify_init_data(init_data(OWNER + 1, T0), TOKEN, OWNER, now=T0 + 60)
    assert not verify_init_data(init_data(OWNER, T0, token="1:another"), TOKEN, OWNER, now=T0 + 60)
    assert not verify_init_data(init_data(OWNER, T0), TOKEN, OWNER, now=T0 + 2 * DAY)  # stale launch
    assert not verify_init_data(init_data(OWNER, T0).replace("auth_date=", "auth_date=1"), TOKEN, OWNER, now=T0)
    assert not verify_init_data("", TOKEN, OWNER)


def test_page_url_keeps_the_token_in_the_fragment():
    url = page_url("https://example.org/analytics", asset="BTC", at=T0, token="v1.1.2.sig")
    assert url == f"https://example.org/analytics/?asset=BTC&at={T0}#k=v1.1.2.sig"
    assert page_url("https://example.org/analytics/") == "https://example.org/analytics/"


# --- candles ----------------------------------------------------------------------------------------------------


def test_aggregate_candles_and_monday_weeks():
    minutes = [(T0 + i * 60, 10 + i, 12 + i, 9 + i, 11 + i, 1.0) for i in range(10)]
    five = aggregate(minutes, 5 * MINUTE)
    assert five == [(T0, 10, 16, 9, 15, 5.0), (T0 + 300, 15, 21, 14, 20, 5.0)]
    monday = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())  # 1 June 2026 is a Monday
    assert bucket(monday + 3 * DAY, WEEK) == monday
    assert bucket(monday - 1, WEEK) == monday - WEEK


def test_resolution_follows_zoom_and_available_data():
    spans = {60: (T0, T0 + 90 * DAY), 300: (T0 - 900 * DAY, T0 + 90 * DAY), 3600: (T0 - 900 * DAY, T0 + 90 * DAY),
             86400: (T0 - 2000 * DAY, T0 + 90 * DAY)}
    assert pick_resolution(4 * HOUR, 1000, spans, T0 + DAY, T0 + DAY + 4 * HOUR) == 60
    assert pick_resolution(4 * HOUR, 1000, spans, T0 - 100 * DAY, T0 - 100 * DAY + 4 * HOUR) == 300  # no minutes yet
    assert pick_resolution(10 * DAY, 1000, spans, T0, T0 + 10 * DAY) == 3600  # 240 <= 333
    assert pick_resolution(30 * DAY, 1000, spans, T0, T0 + 30 * DAY) == 86400  # no 4-hour candles here
    assert pick_resolution(5 * 365 * DAY, 1000, spans, T0 - 1800 * DAY, T0) == 86400


# --- detection ----------------------------------------------------------------------------------------------------


def walk(n: int, seed: int, sigma: float = 0.0006) -> list[float]:
    rng = random.Random(seed)
    price, out = 100.0, []
    for _ in range(n):
        price *= math.exp(rng.gauss(0, sigma))
        out.append(price)
    return out


def test_crypto_move_detection_finds_the_jump_its_onset_and_joins_assets():
    start = T0 - 95 * DAY
    jump_at = 95 * 1440 + 600  # minute index of the jump, 10:00 on the scan day
    series = {}
    for asset, seed in (("BTC", 1), ("ETH", 2)):
        closes = walk(96 * 1440, seed)
        for i in range(jump_at, len(closes)):  # a sudden 4% drop over three minutes
            closes[i] *= 0.96 if i >= jump_at + 2 else 1 - 0.0133 * (i - jump_at + 1)
        series[asset] = MinuteSeries(start, closes)
    events = crypto_events(series, start + 95 * DAY)
    assert len(events) == 1
    e = events[0].to_record()
    assert e["direction"] == "down" and e["strength"] >= 6 and set(e["assets"]) == {"BTC", "ETH"}
    assert abs(e["onset"] - (start + jump_at * 60)) <= 5 * 60  # the last high before the drop
    assert e["id"] == datetime.fromtimestamp(e["onset"], UTC).strftime("crypto-%Y%m%d-%H%M")
    assert e["moves"]["BTC"]["pct"]["15m"] < -3


def test_minute_series_fills_gaps_with_the_previous_close():
    candles = [(T0, 1, 1, 1, 10.0, 0), (T0 + 180, 1, 1, 1, 11.0, 0)]
    s = MinuteSeries.from_candles(candles, T0)
    assert s.closes == [10.0, 10.0, 10.0, 11.0]


def test_stock_move_detection_with_market_reference():
    hours = [(T0 - 200 * DAY + i * HOUR, p) for i, p in enumerate(walk(200 * 24, 3, 0.004))]
    days = [(T0 - 400 * DAY + i * DAY, p) for i, p in enumerate(walk(400, 4, 0.02))]
    t_jump = hours[-30][0]
    hours = [(t, p * (1.12 if t >= t_jump else 1)) for t, p in hours]
    market = ([(t, p) for t, p in hours[:-30]] + [(t, p * 1.04) for t, p in hours[-30:]], days)
    events = nvda_events((hours, days), market, T0 - 5 * DAY)
    assert len(events) == 1
    rec = events[0].to_record()
    assert rec["direction"] == "up" and rec["lead"] == "NVDA" and rec["market_z"] is not None


# --- news and filter decisions ----------------------------------------------------------------------------------


def test_attribution_and_filter_decision_around_a_move():
    onset = T0 + 10 * HOUR
    heads = [
        Headline(onset - 2 * 60, "fj", "Trump imposes 100% tariffs on all Chinese imports effective immediately",
                 "https://t.me/financialjuice/1", "FinancialJuice"),
        Headline(onset + 30 * 60, "fj", "Fed's Barkin: inflation outlook remains uncertain", "", "FinancialJuice"),
        Headline(onset - 5 * HOUR, "fj", "Too early to be a candidate", "", "FinancialJuice"),
    ]
    lifts = {"tariff_shock": {"lift": 2.5}}
    confidence, category, cause, news = attribute_event("crypto", onset, onset, heads, lifts)
    assert confidence == "strong" and category == "tariff_shock"
    assert cause["url"] == "https://t.me/financialjuice/1" and cause["lag_min"] == -2.0
    assert news[0]["title"].startswith("Trump imposes") and all("candidate" not in n["title"] for n in news)
    flt = UrgentFilter.load()
    bot = bot_decision("crypto", onset, onset, heads, flt, 75)
    assert bot["push"] and bot["headline"]["type"] == "tariff_shock"
    quiet = bot_decision("crypto", onset, onset, heads[1:], flt, 75)
    assert not quiet["push"] and quiet["headline"] is None


def test_live_headlines_come_from_the_bot_database(tmp_path):
    from tripwire.storage import Database

    db = Database(tmp_path / "tripwire.db")
    when = datetime.fromtimestamp(T0, UTC)
    for i, (source, title) in enumerate((("tg_financialjuice", "Trump imposes tariffs on EU"),
                                         ("fed_press", "Federal Reserve issues FOMC statement"))):
        db.add_item(item_id=f"i{i}", source_id=source, title=title, url=f"https://x/{i}", tokens=frozenset(),
                    published_at=when + timedelta(minutes=i), fetched_at=when, cluster_id=f"c{i}")
    db.close()
    heads = bot_headlines(tmp_path / "tripwire.db", T0 - 60, T0 + 600, {"fed_press"})
    assert [(h.kind, h.title) for h in heads] == [("fj", "Trump imposes tariffs on EU"),
                                                  ("fed", "Federal Reserve issues FOMC statement")]
    assert bot_headlines(tmp_path / "missing.db", T0, T0 + 60, set()) == []


# --- store and API ----------------------------------------------------------------------------------------------


def sample_store() -> AnalyticsStore:
    store = AnalyticsStore(":memory:")
    store.put_candles("BTC", MINUTE, [(T0 + i * 60, 100, 101, 99, 100.5, 2) for i in range(120)])
    store.put_candles("BTC", HOUR, aggregate(store.candles("BTC", MINUTE, 0, 2**62), HOUR))
    event = {"id": "crypto-20260601-0030", "group": "crypto", "onset": T0 + 1800, "peak": T0 + 2400,
             "direction": "up", "strength": 7.5, "pct": 1.2, "lead": "BTC", "assets": ["BTC"],
             "moves": {"BTC": {"onset": T0 + 1800, "peak": T0 + 2400, "window": "15m", "z": {"15m": 7.5},
                               "pct": {"15m": 1.2}}},
             "market_z": None, "confidence": "weak", "category": "tariff_shock",
             "cause": {"title": "T", "url": "https://t.me/x/1"}, "bot": {"push": True}, "origin": "study"}
    store.put_events([event], {event["id"]: [{"t": T0 + 1700, "source": "FJ", "title": "T", "url": "https://t.me/x/1"}]})
    store.set_meta("labels", {"tariff_shock": "Митний шок"})
    store.set_meta("last_ok", int(datetime.now(UTC).timestamp()))
    return store


def test_store_events_news_and_live_replacement():
    store = sample_store()
    events = store.events()
    assert len(events) == 1 and events[0]["news_count"] == 1 and events[0]["bot"] == {"push": True}
    assert store.event("crypto-20260601-0030")["news"][0]["url"] == "https://t.me/x/1"
    live = dict(store.event("crypto-20260601-0030"), id="crypto-20260602-0000", group="crypto", origin="live",
                onset=T0 + DAY, bot={})
    store.put_events([live], {})
    assert store.delete_events(origin="live", since=T0 + DAY, group="crypto") == 1
    assert [e["id"] for e in store.events()] == ["crypto-20260601-0030"]  # study history stays
    store.close()


def serve(store, access):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(store), access))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def get(url, auth=None):
    request = urllib.request.Request(url, headers={"Authorization": auth} if auth else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def test_api_requires_the_owner_and_serves_data(tmp_path):
    from tripwire.storage import Database

    bot_db = Database(tmp_path / "tripwire.db")
    store = sample_store()
    server, base = serve(store, Access(TOKEN, OWNER, tmp_path / "tripwire.db"))
    try:
        status, body, headers = get(base + "/analytics/")
        assert status == 200 and b"<title>" in body and "frame-ancestors" in headers["Content-Security-Policy"]
        assert get(base + "/analytics/../config/profile.toml")[0] == 404
        assert get(base + "/analytics/api/health")[0] == 200
        assert get(base + "/analytics/api/events")[0] == 401
        assert get(base + "/analytics/api/events", "Bearer v1.1.2.forged")[0] == 401
        link = "Bearer " + sign_link(TOKEN, OWNER)
        status, body, _ = get(base + "/analytics/api/events", link)
        assert status == 200 and json.loads(body)["events"][0]["push"] is True
        status, body, _ = get(base + "/analytics/api/events", "tma " + init_data(OWNER, int(datetime.now(UTC).timestamp())))
        assert status == 200
        status, body, _ = get(base + f"/analytics/api/candles?asset=BTC&from={T0}&to={T0 + 2 * HOUR}&px=1200", link)
        data = json.loads(body)
        assert data["res"] == 60 and len(data["candles"]) >= 120
        assert json.loads(get(base + "/analytics/api/event/crypto-20260601-0030", link)[1])["news"][0]["title"] == "T"
        assert get(base + "/analytics/api/event/../../etc", link)[0] in (400, 404)
        meta = json.loads(get(base + "/analytics/api/meta", link)[1])
        assert meta["labels"]["tariff_shock"] == "Митний шок" and "60" in meta["assets"]["BTC"]
        bot_db.set_json(REVOKED_KEY, int(datetime.now(UTC).timestamp()) + 5)  # /analytics revoke
        access_fresh = Access(TOKEN, OWNER, tmp_path / "tripwire.db")
        assert not access_fresh.check(link, "1.2.3.4")
    finally:
        server.shutdown()
        server.server_close()
        store.close()
        bot_db.close()


def test_failed_attempts_are_throttled(tmp_path):
    access = Access(TOKEN, OWNER, tmp_path / "none.db")
    for _ in range(20):
        assert not access.check("Bearer nope", "5.6.7.8")
    assert access.blocked("5.6.7.8") and not access.blocked("9.9.9.9")


# --- the bot's side ---------------------------------------------------------------------------------------------


class FakeTelegram:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, *, silent=False, reply_markup=None, **kw):
        self.sent.append((text, reply_markup))
        return {"message_id": len(self.sent)}


def bot(db, rules, url):
    from conftest import ROOT

    return BotController(
        telegram=FakeTelegram(), owner_id=OWNER, prefs=PreferencesStore(db, ROOT / "config" / "profile.example.toml"),
        db=db, rules=rules, sources=[], metrics=Metrics(), tz="Europe/Kyiv", ai_model=None, ai_budget=0.1,
        analytics_url=url, analytics_link=lambda: sign_link(TOKEN, OWNER),
    )


def test_analytics_command_buttons_and_revoke(db, rules):
    off = run(bot(db, rules, None).handle_command("/analytics"))
    assert "не налаштована" in off.text
    b = bot(db, rules, "https://example.org/analytics/")
    reply = run(b.handle_command("/analytics"))
    markup = reply.markup()["inline_keyboard"]
    assert markup[0][0]["web_app"]["url"] == "https://example.org/analytics/"
    assert markup[1][0]["url"].startswith("https://example.org/analytics/#k=v1.")
    run(b.handle_command("/analytics revoke"))
    assert db.get_json(REVOKED_KEY) > 0
    settings = run(b.handle_command("/settings")).markup()["inline_keyboard"]
    assert settings[-1][0]["web_app"]["url"] == "https://example.org/analytics/"
    assert Reply("x", [[("a", "webapp:https://e/")]]).markup() == {
        "inline_keyboard": [[{"text": "a", "web_app": {"url": "https://e/"}}]]}


def test_urgent_market_alert_has_a_chart_button(db, rules, prefs):
    sender = FakeTelegram()
    notifier = Notifier(sender, OWNER, rules, lambda: prefs, db, analytics_url="https://example.org/analytics/")
    alert = sample_alerts()[0]
    alert.channel, alert.assets = "market", ["BTC", "ETH"]
    markup = notifier.chart_markup(alert)
    url = markup["inline_keyboard"][0][0]["web_app"]["url"]
    assert url.startswith("https://example.org/analytics/?asset=BTC&at=") and "#k=" not in url
    alert.channel = "portfolio"
    assert notifier.chart_markup(alert) is None  # nothing about the portfolio goes to the page
    assert Notifier(sender, OWNER, rules, lambda: prefs, db).chart_markup(sample_alerts()[0]) is None


def test_quarterly_review_reminder_once_per_quarter_with_live_stats(db, tmp_path):
    from tripwire.monitoring import review

    store = AnalyticsStore(tmp_path / "analytics.db")
    now = datetime(2027, 1, 2, 9, tzinfo=UTC)
    base = {"group": "crypto", "peak": 0, "direction": "up", "strength": 7, "pct": 1, "lead": "BTC",
            "assets": ["BTC"], "moves": {}, "market_z": None, "origin": "live"}
    store.put_events([
        {**base, "id": "crypto-20261201-0000", "onset": int((now - timedelta(days=30)).timestamp()),
         "confidence": "strong", "category": "tariff_shock", "bot": {"push": True, "sent": {"title": "x"}}},
        {**base, "id": "crypto-20261202-0000", "onset": int((now - timedelta(days=20)).timestamp()),
         "confidence": "weak", "category": "exchange_hack", "bot": {"push": False, "sent": None}},
        {**base, "id": "crypto-20261203-0000", "onset": int((now - timedelta(days=10)).timestamp()),
         "confidence": "none", "category": None, "bot": {"push": False}},
    ], {})
    store.close()
    text = review.check(db, tmp_path / "analytics.db", now)
    assert "2027Q1" in text and "різких рухів 3, з новиною-причиною 2" in text and "бот надіслав 1" in text
    assert "Пропусків із відомою причиною: 1" in text
    assert review.check(db, tmp_path / "analytics.db", now) is None  # once per quarter
    assert review.due_quarter(datetime(2027, 2, 1).date(), None) is None


# --- significant moves (absolute thresholds, docs/MOVES_STUDY.md) ---------------------------------------------


def test_significant_moves_jump_drift_and_noise():
    from analytics.detect import significant_events, significant_moves

    step = 15 * MINUTE
    times = [T0 + i * step for i in range(4 * 24 * 20)]
    flat = [100.0 + (0.3 if i % 2 else -0.3) for i in range(len(times))]
    assert significant_moves("BTC", times, flat, 5.0) == []  # wiggles below the threshold never count
    jump = list(flat)
    k = 4 * 24 * 5
    for i in range(k, len(jump)):  # -8 % within an hour on day 5, then flat
        jump[i] = 92.0 + (0.3 if i % 2 else -0.3) if i >= k + 4 else 100.0 - 2.0 * (i - k + 1)
    for i in range(k + 4 * 24 * 7, len(jump)):  # a slow recovery of +7 % over 3 days, a week later
        jump[i] = min(98.5, 92.0 + 0.1 * (i - k - 4 * 24 * 7))
    moves = significant_moves("BTC", times, jump, 5.0)
    down = next(m for m in moves if m["direction"] == "down")
    assert down["reaction"] == "instant" and down["reach"] <= 3600 and abs(down["onset"] - times[k - 1]) <= step
    assert down["windows"]["4h"] <= -7 and down["outcome"] == "held"
    up = next(m for m in moves if m["direction"] == "up")
    assert up["reaction"] == "drift" and up["reach"] > 4 * 3600
    eth = [dict(down, asset="ETH", pct=down["pct"] - 1, onset=down["onset"] + 600)]
    events = significant_events({"BTC": [down], "ETH": eth})
    assert len(events) == 1 and set(events[0]["assets"]) == {"BTC", "ETH"} and events[0]["lead"] == "ETH"


def test_significant_attribution_looks_back_hours_for_jumps():
    from analytics.live import attribute_significant, catch_window

    onset = T0 + 10 * HOUR
    heads = [Headline(onset - 40 * 60, "fj", "Trump imposes 100% tariffs on all Chinese imports effective immediately",
                      "https://t.me/financialjuice/2", "FinancialJuice"),
             Headline(onset - 30 * HOUR, "fj", "Trump imposes 25% tariffs on EU cars", "", "FinancialJuice")]
    confidence, category, cause, news = attribute_significant("crypto", onset, "instant", heads,
                                                              {"tariff_shock": {"lift": 3.0}})
    assert confidence == "strong" and category == "tariff_shock" and cause["lag_h"] < 0
    assert len(news) == 1  # 30 hours before an instant jump is outside its window
    _, _, _, drift_news = attribute_significant("crypto", onset, "drift", heads, {"tariff_shock": {"lift": 3.0}})
    assert len(drift_news) == 2  # a drift looks two days back
    assert catch_window({"onset": onset, "reaction": "instant", "reach": 1800}) == (onset - 3600, onset + 1800)


def test_impact_and_criteria_endpoints(tmp_path):
    import json as _json

    from tripwire.market.alert_impact import SCHEMA as IMPACT
    from tripwire.storage import Database

    bot_db = Database(tmp_path / "tripwire.db")
    bot_db.ensure_schema(IMPACT)
    now = datetime.now(UTC)
    bot_db.execute("INSERT INTO alert_impact (item_id, title, event_type, label, asset, provider, symbol, threshold, "
                   "sent_at, changes, max_up, max_down, reach_s, reaction, outcome, verdict) VALUES "
                   "('a', 'Example alert', 'urgent:war_major', 'Війна', 'BTC', 'binance', 'BTCUSDT', 5, ?, ?, 0.5, "
                   "-6.2, 7200, 'instant', '', 'pending')", ((now - timedelta(days=2)).isoformat(),
                                                             _json.dumps({"1h": -2.0, "24h": -6.0})))
    bot_db.set_json("preferences", {"impact_thresholds": {"BTC": 5.0}, "urgent_event_threshold": 75})
    store = sample_store()
    store.set_meta("threshold_table", [{"asset": "BTC", "threshold": 5.0, "moves": 10}])
    server, base = serve(store, Access(TOKEN, OWNER, tmp_path / "tripwire.db"))
    try:
        from analytics.server import Api

        api = Api(store, tmp_path / "tripwire.db")
        status, data = api.impact({"days": ["30"]})
        assert status == 200 and data["summary"]["alerts"] == 1 and data["summary"]["affected"] == 1
        assert data["rows"][0]["verdict"] == "affected" and data["rows"][0]["changes"]["24h"] == -6.0
        assert api.impact({"days": ["x"]})[0] == 400
        crit = api.criteria()
        assert crit["prefs"]["impact_thresholds"] == {"BTC": 5.0} and crit["threshold_table"][0]["moves"] == 10
        assert any(t["id"] == "export_controls" and not t["urgent"] for t in crit["types"])
        link = "Bearer " + sign_link(TOKEN, OWNER)
        assert get(base + "/analytics/api/impact?days=all")[0] == 401
        assert get(base + "/analytics/api/criteria", link)[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        store.close()
        bot_db.close()
