"""Sharp price moves: windows, restart after an alert, the previous close for stocks, likely causes, delivery."""

from datetime import datetime, timedelta, timezone

from conftest import raw, run
from tripwire.delivery.notifier import Notifier
from tripwire.market.price_watch import PriceMove, PriceWatch, format_moves, likely_causes
from tripwire.market.prices import Bar, ProviderRouter
from tripwire.pipeline.pipeline import Pipeline
from tripwire.preferences import Preferences
from tripwire.urgent.filter import UrgentFilter

FILTER = UrgentFilter.load()
NOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)  # Thursday
THRESHOLDS = {"BTC": 5.0, "ETH": 7.0, "NVDA": 7.0}


class Prices:
    def __init__(self, **series):
        self.series = series

    async def bars(self, symbol, interval, start, end):
        if symbol not in self.series:
            raise RuntimeError("no data")
        return [b for b in self.series[symbol] if start <= b.start <= end]


def path(now, *prices, step=30):
    return [Bar(now - timedelta(minutes=step * (len(prices) - 1 - i)), p) for i, p in enumerate(prices)]


def watch(db, clock, **series):
    prices = Prices(**series)
    return PriceWatch(db, ProviderRouter({"binance": prices, "yahoo": prices}), lambda: clock["now"]), prices


def check(w, assets):
    return run(w.check(FILTER.watched(assets), THRESHOLDS))


def test_crypto_counts_from_the_four_hour_extreme_and_restarts_after_an_alert(db):
    clock = {"now": NOW}
    w, prices = watch(db, clock, BTCUSDT=path(NOW, 59000, 60000, 58000, 56900))
    move = check(w, ["BTC"])[0]
    assert round(move.pct, 1) == -5.2 and move.reference == 60000 and move.price == 56900
    assert check(w, ["BTC"])  # not committed (delivery failed): offered again
    w.commit([move])
    clock["now"] = NOW + timedelta(minutes=30)
    prices.series["BTCUSDT"] += [Bar(clock["now"], 55500)]  # -7.5 % from the high, but -2.5 % from the alert
    assert check(w, ["BTC"]) == []
    clock["now"] = NOW + timedelta(minutes=60)
    prices.series["BTCUSDT"] += [Bar(clock["now"], 53900)]
    assert round(check(w, ["BTC"])[0].pct, 1) == -5.3


def test_slow_drift_thresholds_rebounds_and_missing_data(db):
    clock = {"now": NOW}
    slow = path(NOW, 60000, 59000, 58000, 57000, 56000, step=150)
    w, _ = watch(db, clock, BTCUSDT=slow, ETHUSDT=path(NOW, 2000, 1880))
    assert check(w, ["BTC", "ETH"]) == []  # 3.4 % within 4 hours; ETH needs 7 %
    w, _ = watch(db, clock, ETHUSDT=path(NOW, 2000, 2160))
    assert [(m.symbol, round(m.pct)) for m in check(w, ["BTC", "ETH"])] == [("ETH", 8)]  # BTC without data is skipped


def test_stock_counts_from_the_previous_close_while_the_market_is_open(db):
    clock = {"now": NOW}
    series = [Bar(NOW - timedelta(days=1), 170.0), Bar(NOW - timedelta(hours=1), 160.0), Bar(NOW, 157.0)]
    w, _ = watch(db, clock, NVDA=series)
    assert round(check(w, ["NVDA"])[0].pct, 1) == -7.6
    clock["now"] = NOW + timedelta(hours=8)  # closed: the last bar is old
    assert check(w, ["NVDA"]) == []


def test_message_lists_likely_causes_first(db, rules, prefs):
    pipeline = Pipeline(db, rules, lambda: prefs, urgent=FILTER)
    run(pipeline.process([
        raw("Trump Media gave its bitcoin lender the right to sell coins", url="https://e.com/1"),
        raw("Real Madrid wins the cup", url="https://e.com/2"),
        raw("U.S. says AI discoveries affect cryptography in use. Is bitcoin's math at risk?", url="https://e.com/3"),
    ]))
    now = datetime.now(timezone.utc)
    moves = [PriceMove("BTC", "crypto", -5.2, 56900, 60000, now - timedelta(hours=2), now)]
    news = likely_causes(db, FILTER, moves, now)
    assert news[0].url == "https://e.com/3" and len(news) == 2
    text = format_moves(moves, news)
    assert "BTC −5.2%" in text and "$60,000" in text and "зв'язок не доведено" in text
    assert "поки немає" in format_moves(moves, [])


def test_price_alert_follows_the_news_switches(db, rules):
    class Sender:
        sent = []

        async def send_message(self, chat_id, text, *, silent=False, **kw):
            self.sent.append((text, silent))

    prefs, sender = Preferences(quiet_start="23:00", quiet_end="07:30"), Sender()
    night = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)
    notifier = Notifier(sender, 1, rules, lambda: prefs, db, clock=lambda: night)
    text = format_moves([PriceMove("BTC", "crypto", -5.2, 56900, 60000, night, night)], [])
    assert run(notifier.send_price_alert(text, asset="BTC", at=night)) and sender.sent == [(text, False)]
    prefs.urgent_in_quiet = "hold"
    assert run(notifier.send_price_alert(text, asset="BTC", at=night)) and db.deferred_count() == 1
    prefs.news_enabled = False
    assert run(notifier.send_price_alert(text, asset="BTC", at=night)) and len(sender.sent) == 1


def test_command_sets_the_threshold(db, rules):
    from test_bot import controller

    bot, _ = controller(db, rules)
    bot.urgent = FILTER
    assert "BTC: повідомлення про рух ціни від 4%" in run(bot.handle_command("/urgent price btc 4")).text
    run(bot.handle_command("/urgent price off"))
    assert bot.prefs.current.price_thresholds["BTC"] == 4.0 and not bot.prefs.current.price_alerts
