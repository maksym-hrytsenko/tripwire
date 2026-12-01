"""Urgent pushes: the crypto event classifier, the hard limits (daily cap, interval), deduplication and merging,
the /crypto command, the offline simulation and the study helpers (synthetic prices, no network)."""

import math
import random
from array import array
from datetime import datetime, timedelta, timezone

import pytest

from conftest import raw, run
from tripwire.crypto import research
from tripwire.crypto.events import CryptoClassifier
from tripwire.crypto.history import EPOCH, HistoricalItem, MinuteSeries
from tripwire.crypto.simulation import load_steps, simulate
from tripwire.delivery.notifier import Notifier
from tripwire.models import Severity
from tripwire.pipeline.gate import UrgentGate
from tripwire.pipeline.normalize import title_tokens
from tripwire.pipeline.pipeline import Pipeline

CLASSIFIER = CryptoClassifier.load()
WATCHED = ["BTC", "ETH"]
HACK = "Bybit exchange hacked: $1.5 billion in ETH stolen from its cold wallet"


def classify(text, watched=WATCHED, **kw):
    return CLASSIFIER.classify(text, watched, **kw)


# --- classifier --------------------------------------------------------------------------------------


def test_classifier_types_coins_and_amounts():
    hack = classify(HACK)
    assert hack.type.id == "exchange_hack" and hack.coins == ["ETH"] and hack.entity == "bybit"
    assert hack.amount_usd == pytest.approx(1.5e9) and hack.type.urgent
    assert classify("Federal Reserve announces emergency rate cut of 50 basis points").coins == WATCHED  # macro
    assert classify("Binance halts withdrawals amid liquidity crisis").type.id == "exchange_failure"
    assert classify("Tether's USDT loses its dollar peg, trades at $0.92").type.id == "stablecoin_depeg"
    assert classify("SEC approves spot Ether ETFs").type.id == "etf_decision"
    assert classify("Apple unveils a new iPhone") is None  # not crypto at all
    assert classify("Strategy buys another 10,000 bitcoin").type.urgent is False  # adoption never moved prices


def test_classifier_penalises_speculation_and_other_coins():
    plain = classify("Coinbase hacked, $400 million stolen")
    guess = classify("Could Coinbase be hacked next? Analysts say $400 million at risk")
    meme = classify("My thoughts on the Coinbase hack lol, $400 million gone")
    assert plain.score > guess.score > meme.score
    solana = classify("Solana network halts block production for five hours")
    assert solana.coins == [] and not solana.can_be_urgent(0)  # not a watched coin
    assert classify("Solana network halts block production", ["BTC", "ETH", "SOL"]).coins == ["SOL"]
    assert CLASSIFIER.amount("$1.46B and $600 million, then $230M") == pytest.approx(1.46e9)


def test_only_urgent_types_above_threshold_can_push():
    hack = classify(HACK)
    assert hack.can_be_urgent(hack.score) and not hack.can_be_urgent(hack.score + 1)
    moved = classify("Bitcoin crashes 12% to $50,000 as liquidations top $1 billion")
    assert moved.type.id == "price_action" and not moved.can_be_urgent(0)  # the move has already happened


# --- gate ----------------------------------------------------------------------------------------------


def admit(gate, item_id, title, at, *, key="exchange_hack:-", event_type="crypto:exchange_hack", coins=("BTC",),
          limit=2, interval=120, merge=6):
    return gate.admit(item_id=item_id, key=key, event_type=event_type, coins=list(coins), tokens=title_tokens(title),
                      line=title, now=at, daily_limit=limit, min_interval=timedelta(minutes=interval),
                      merge_window=timedelta(hours=merge))


def test_gate_daily_cap_interval_and_merge(db):
    gate = UrgentGate(db)
    t0 = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    assert admit(gate, "a", "Bybit hacked for $1.5 billion", t0, key="exchange_hack:bybit").action == "push"
    merged = admit(gate, "b", "Bybit loses $1.5B in a cold wallet hack", t0 + timedelta(minutes=5),
                   key="exchange_hack:bybit")
    assert merged.action == "merge" and merged.target["item_id"] == "a"
    assert gate.record("a")["related"] == ["Bybit loses $1.5B in a cold wallet hack"]
    too_soon = admit(gate, "c", "SEC sues Kraken", t0 + timedelta(minutes=30), key="enforcement:kraken",
                     event_type="crypto:enforcement")
    assert too_soon.action == "limited" and "інтервал" in too_soon.reason
    assert admit(gate, "d", "USDT loses peg", t0 + timedelta(hours=3), key="stablecoin_depeg:usdt",
                 event_type="crypto:stablecoin_depeg").action == "push"
    capped = admit(gate, "e", "Fed emergency cut", t0 + timedelta(hours=6), key="central_bank:fed",
                   event_type="crypto:central_bank")
    assert capped.action == "limited" and "ліміт" in capped.reason
    assert admit(gate, "f", "Fed emergency cut", t0 + timedelta(hours=33), key="central_bank:fed",
                 event_type="crypto:central_bank").action == "push"  # a new 24-hour window
    assert UrgentGate(db).count_today(t0 + timedelta(hours=33)) == 1  # the state survives a restart
    again = admit(gate, "g", "Bybit names new CFO after the hack", t0 + timedelta(hours=40), key="exchange_hack:bybit")
    assert again.action == "limited" and "14 днів" in again.reason  # a follow-up days later is not a new event


def test_gate_merges_similar_wording_without_an_entity(db):
    gate = UrgentGate(db)
    t0 = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    admit(gate, "a", "Major exchange hacked, $900 million in bitcoin stolen", t0)
    assert admit(gate, "b", "Hackers stole $900 million in bitcoin from a major exchange",
                 t0 + timedelta(minutes=20)).action == "merge"
    other = admit(gate, "c", "Different platform drained by an unrelated exploit", t0 + timedelta(hours=3))
    assert other.action == "push"


# --- pipeline and delivery -----------------------------------------------------------------------------


class Sender:
    def __init__(self):
        self.sent, self.edited = [], []

    async def send_message(self, chat_id, text, *, silent=False, **kw):
        self.sent.append((text, silent))
        return {"message_id": len(self.sent)}

    async def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((message_id, text))


def pipeline(db, rules, prefs, **kw):
    prefs.crypto_urgent_threshold = 75  # independent of the calibrated base scores
    return Pipeline(db, rules, lambda: prefs, crypto=CLASSIFIER, **kw)


def test_general_news_are_archived_and_crypto_events_pushed(db, rules, prefs):
    p = pipeline(db, rules, prefs)
    tariff = raw("National Bank of Ukraine raises key policy rate to 17%, tightens hryvnia FX rules", source="tg_nbu",
                 official=True, weight=1.3)
    alerts, decisions = run(p.process([tariff, raw(HACK, source="coindesk")]))
    assert decisions[0].outcome == "below_threshold" and decisions[0].severity == Severity.IMPORTANT
    assert [a.channel for a in alerts] == ["crypto"]
    alert = alerts[0]
    assert alert.severity == Severity.URGENT and alert.coins == ["ETH"] and "Чому терміново" in alert.why
    assert db.query("SELECT event_type FROM items WHERE title = ?", (HACK,))[0][0] == "crypto:exchange_hack"


def test_limits_keep_extra_events_in_the_archive(db, rules, prefs):
    prefs.urgent_daily_limit = 1
    p = pipeline(db, rules, prefs)
    first, _ = run(p.process([raw(HACK, source="coindesk")]))
    second, decisions = run(p.process([raw("Kraken halts all withdrawals and files for bankruptcy",
                                            source="theblock")]))
    assert len(first) == 1 and second == []
    assert decisions[0].outcome == "rate_limited" and decisions[0].severity == Severity.IMPORTANT
    row = db.query("SELECT severity, notified_at FROM items WHERE title LIKE 'Kraken%'")[0]
    assert (row["severity"], row["notified_at"]) == ("important", None)  # available in /news


def test_related_news_edit_the_first_message(db, rules, prefs, monkeypatch):
    monkeypatch.setattr("tripwire.delivery.notifier.MIN_INTERVAL", 0.0)
    prefs.quiet_enabled = False
    p = pipeline(db, rules, prefs)
    sender = Sender()
    notifier = Notifier(sender, 1, rules, lambda: prefs, db)
    alerts, _ = run(p.process([raw(HACK, source="coindesk")]))
    run(notifier.deliver(alerts))
    assert len(sender.sent) == 1 and "🎯 Чому терміново" in sender.sent[0][0]
    rewrite = raw("Bybit exchange hacked, $1.5 billion in ETH stolen from cold wallet", source="theblock")
    related = raw("Bybit CEO confirms hack, says $1.4B in ETH was drained", source="cointelegraph")
    alerts, decisions = run(p.process([rewrite, related]))
    assert [d.outcome for d in decisions] == ["same_event", "merged"]
    run(notifier.deliver(alerts))
    assert len(sender.sent) == 1  # no new notification
    message_id, text = sender.edited[-1]
    assert message_id == 1 and "Також про цю подію" in text and "Cointelegraph" in text and "Theblock" in text


def test_portfolio_push_needs_a_catastrophe_in_a_large_direct_holding(db, rules, prefs):
    from test_portfolio import sample_portfolio
    from tripwire.portfolio.matcher import PortfolioMatcher

    p = pipeline(db, rules, prefs, portfolio=PortfolioMatcher(sample_portfolio))
    alerts, decisions = run(p.process([raw("Apple unexpectedly suspends dividend and withdraws guidance")]))
    assert alerts == [] and decisions[0].severity == Severity.IMPORTANT  # bad, but no catastrophe
    alerts, _ = run(p.process([raw("Apple files for Chapter 11 bankruptcy protection")]))
    assert len(alerts) == 1 and alerts[0].channel == "portfolio" and "катастрофа" in alerts[0].why
    prefs.portfolio_push_min_weight = 20.0  # AAPL is 10 % of the sample portfolio
    alerts, _ = run(p.process([raw("Alphabet files for bankruptcy, Google shares halted", source="other")]))
    assert alerts == []


# --- simulation -----------------------------------------------------------------------------------------


def test_simulated_timeline_matches_expectations(prefs):
    results = run(simulate(load_steps(), prefs))
    wrong = [(r.step.title, r.step.expect, r.outcome, r.score) for r in results if not r.ok]
    assert wrong == []
    pushes = [r for r in results if r.outcome == "push"]
    for a, b in zip(pushes, pushes[1:]):
        assert b.at - a.at >= timedelta(minutes=prefs.urgent_min_interval_minutes)
    assert {r.outcome for r in results} >= {"push", "merge", "limited", "archive"}


# --- bot -------------------------------------------------------------------------------------------------


def test_bot_crypto_command(db, rules):
    from test_bot import controller

    bot, _ = controller(db, rules)
    bot.crypto = CLASSIFIER
    view = run(bot.handle_command("/crypto")).text
    assert "BTC, ETH" in view and "ліміт: 2" in view and "Злам біржі" in view
    run(bot.handle_command("/crypto add sol"))
    assert bot.prefs.current.crypto_coins == ["BTC", "ETH", "SOL"]
    run(bot.handle_command("/crypto remove BTC"))
    assert bot.prefs.current.crypto_coins == ["ETH", "SOL"]
    run(bot.handle_command("/crypto threshold 85"))
    run(bot.handle_command("/crypto limit 1"))
    run(bot.handle_command("/crypto interval 240"))
    p = bot.prefs.current
    assert (p.crypto_urgent_threshold, p.urgent_daily_limit, p.urgent_min_interval_minutes) == (85, 1, 240)
    assert "⚠️" in run(bot.handle_command("/crypto limit 50")).text
    check = run(bot.handle_command(f"/crypto check {HACK}")).text
    assert "Злам біржі" in check and "ETH" in check
    assert "Тип" not in run(bot.handle_command("/crypto check Apple unveils a new iPhone")).text
    assert "🔴" in run(bot.handle_command("/crypto types")).text
    explained = run(bot.handle_command("/thresholds")).text
    assert "самі вони ніколи не змінюються" in explained
    assert "термінові" in run(bot.handle_command("/help")).text.lower()


# --- study helpers ------------------------------------------------------------------------------------------


def synthetic_series(minutes: int, jump_at: int, jump: float, seed: int = 3) -> MinuteSeries:
    rng = random.Random(seed)
    closes, price = array("f"), 30000.0
    for i in range(minutes):
        price *= math.exp(rng.gauss(0, 0.0004)) * (1 + jump if i == jump_at else 1)
        closes.append(price)
    return MinuteSeries("BTCUSDT", closes)


def test_reaction_measurement_and_backtest_on_synthetic_prices():
    days = 40
    event = EPOCH + timedelta(days=days - 3, hours=12)
    series = {"BTC": synthetic_series(days * 1440, int((event - EPOCH).total_seconds() // 60), 0.03)}
    vol = {c: research.Volatility(s) for c, s in series.items()}
    item = HistoricalItem(event, HACK, "reddit")
    moves, zs, pre = research.measure(item, series, vol, ("5m", "1h"))
    assert moves["BTC"]["5m"] == pytest.approx(3.0, abs=0.5) and zs["BTC"]["5m"] > research.SHARP_Z
    assert abs(pre["BTC"]) < research.SHARP_Z  # nothing moved before the headline
    quiet = HistoricalItem(event - timedelta(days=2), "calm", "reddit")
    _, quiet_z, _ = research.measure(quiet, series, vol, ("5m", "1h"))
    assert abs(quiet_z["BTC"]["1h"]) < research.SHARP_Z

    stream = [item, HistoricalItem(event + timedelta(minutes=10), "Bybit CEO confirms $1.4 billion ETH hack", "x"),
              HistoricalItem(event + timedelta(minutes=40), "Kraken halts all withdrawals and files for bankruptcy", "x"),
              HistoricalItem(event + timedelta(hours=1), "Bitcoin price prediction: could BTC hit $200k?", "x")]
    pushes, candidates, limited = research.backtest(
        stream, CLASSIFIER, coins=WATCHED, threshold=60, daily_limit=2, min_interval=timedelta(hours=2),
        merge_window=timedelta(hours=6), series=series)
    assert [p.title for p in pushes] == [HACK] and pushes[0].merged == 1 and pushes[0].sharp is True
    assert candidates == 3 and limited == 1
    stats = research.summarize([research.Measured(item, "exchange_hack", 80, moves, zs, pre)], "exchange_hack")
    assert stats.events == 1 and stats.sharp_share == 1.0
    assert "| exchange_hack | 1 |" in research.markdown([stats])
