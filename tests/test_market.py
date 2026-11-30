"""Market feedback loop: reaction windows, noise baseline, tracking, statistics, score adjustment."""

from datetime import datetime, timedelta, timezone

import pytest

from conftest import raw, run
from tripwire.delivery.formatter import LABELS, format_alert, format_history
from tripwire.market.assets import Asset, AssetCatalog
from tripwire.market.feedback import MarketFeedback
from tripwire.market.prices import Bar, PriceError, ProviderRouter, SimulatedPrices, parse_binance, parse_yahoo
from tripwire.market.reaction import measure_reaction, parse_window, plan_for, robust_sigma
from tripwire.market.simulation import simulate_market
from tripwire.market.stats import ImpactStats
from tripwire.market.tracker import MAX_ATTEMPTS, ReactionTracker, TrackedEvent
from tripwire.models import Severity
from tripwire.pipeline.pipeline import Pipeline
from tripwire.sources.simulator import load_scenarios

UTC = timezone.utc
# A Wednesday during the US session.
EVENT = datetime(2026, 11, 18, 16, 0, tzinfo=UTC)
WINDOWS = ["5m", "1h", "1d"]


def minute_bars(start, end, price_fn, *, session=False):
    bars, t = [], start
    while t < end:
        trading = not session or (t.weekday() < 5 and 14 * 60 + 30 <= t.hour * 60 + t.minute < 21 * 60)
        if trading:
            bars.append(Bar(t, price_fn(t)))
        t += timedelta(minutes=1)
    return bars


def wiggle(t):
    """Deterministic noise: ±0.05 % zig-zag around 100."""
    return 100.0 * (1 + 0.0005 * ((-1) ** (t.minute + t.hour)))


def asset(symbol="SYM", **kw):
    return Asset(id=kw.pop("id", symbol), label=kw.pop("label", symbol), provider="sim", symbol=symbol, **kw)


# --- windows and the baseline ------------------------------------------------------------


def test_parse_window_and_plans():
    assert parse_window("5m") == timedelta(minutes=5)
    assert parse_window("1h") == timedelta(hours=1)
    assert parse_window("1d") == timedelta(days=1)
    with pytest.raises(ValueError):
        parse_window("5x")
    assert plan_for(timedelta(minutes=5)).interval == "1m"
    assert plan_for(timedelta(hours=1)).interval == "5m"
    assert plan_for(timedelta(days=1)).interval == "1h"


def test_robust_sigma_ignores_outliers():
    calm = [0.1, -0.1] * 50
    assert robust_sigma(calm) == pytest.approx(0.14826)
    assert robust_sigma(calm + [25.0, -30.0]) == pytest.approx(0.14826)


def test_shock_is_far_outside_the_noise():
    def price(t):
        base = wiggle(t)
        return base * 1.02 if t >= EVENT + timedelta(minutes=2) else base

    bars = minute_bars(EVENT - timedelta(days=6), EVENT + timedelta(minutes=10), price)
    reaction = measure_reaction(bars, EVENT, timedelta(minutes=5))
    assert reaction.status == "ok"
    assert reaction.move == pytest.approx(2.0, abs=0.15)
    assert abs(reaction.z) > 10
    assert reaction.impact(2.0) is True


def test_ordinary_move_is_noise():
    bars = minute_bars(EVENT - timedelta(days=6), EVENT + timedelta(minutes=10), wiggle)
    reaction = measure_reaction(bars, EVENT, timedelta(minutes=5))
    assert reaction.status == "ok"
    assert reaction.impact(2.0) is False


def test_closed_market_skips_intraday_windows_but_not_the_day():
    saturday = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    bars = minute_bars(saturday - timedelta(days=6), saturday + timedelta(days=3), wiggle, session=True)
    assert measure_reaction(bars, saturday, timedelta(minutes=5)).status == "closed"
    hourly = [b for b in bars if b.start.minute == 0]
    day = measure_reaction(hourly, saturday, timedelta(days=1))
    assert day.status in ("closed", "no_baseline")  # no new bar until Monday


def test_crypto_trades_around_the_clock():
    saturday = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    bars = minute_bars(saturday - timedelta(days=6), saturday + timedelta(minutes=10), wiggle)
    assert measure_reaction(bars, saturday, timedelta(minutes=5), around_the_clock=True).status == "ok"


def test_yield_move_is_absolute():
    def price(t):
        return 4.20 + (0.10 if t >= EVENT else 0.0) + 0.001 * ((-1) ** t.minute)

    bars = minute_bars(EVENT - timedelta(days=6), EVENT + timedelta(minutes=10), price)
    reaction = measure_reaction(bars, EVENT, timedelta(minutes=5), measure="diff")
    assert reaction.move == pytest.approx(0.10, abs=0.005)
    assert asset(measure="diff").format_move(reaction.move) == "+10 б.п."


def test_no_bars_means_no_data():
    assert measure_reaction([], EVENT, timedelta(minutes=5)).status == "no_data"


# --- providers --------------------------------------------------------------------------


def test_parse_yahoo_skips_gaps():
    payload = {"chart": {"result": [{"timestamp": [1763481600, 1763481660, 1763481720],
                                     "indicators": {"quote": [{"close": [6000.5, None, 6001.25]}]}}], "error": None}}
    bars = parse_yahoo(payload)
    assert [b.close for b in bars] == [6000.5, 6001.25]
    assert bars[0].start == datetime(2025, 11, 18, 16, 0, tzinfo=UTC)
    with pytest.raises(PriceError):
        parse_yahoo({"chart": {"result": None, "error": {"code": "Not Found", "description": "No data found"}}})


def test_parse_binance():
    bars = parse_binance([[1763481600000, "90000", "90100", "89900", "90050.5", "12", 1763481659999]])
    assert bars == [Bar(datetime(2025, 11, 18, 16, 0, tzinfo=UTC), 90050.5)]


def test_catalog_watch_list():
    catalog = AssetCatalog.load()
    ids = [a.id for a in catalog.for_event("tariffs_trade")]
    assert ids == ["SPX", "SX5E", "EURUSD"]
    assert [a.id for a in catalog.for_event("unknown")] == ["SPX", "EURUSD"]
    stock = asset("AAPL", id="T:AAPL")
    assert [a.id for a in catalog.for_event("portfolio", [stock])] == ["T:AAPL", "SPX"]
    assert catalog.get("BTC").around_the_clock


# --- tracker ----------------------------------------------------------------------------


class Prices:
    def __init__(self, sim, fail=False):
        self.sim, self.fail, self.calls = sim, fail, 0

    async def bars(self, symbol, interval, start, end):
        self.calls += 1
        if self.fail:
            raise PriceError("down")
        return await self.sim.bars(symbol, interval, start, end)


def make_tracker(db, prices, windows=WINDOWS):
    return ReactionTracker(db, ProviderRouter({"sim": prices}), windows)


def test_tracker_measures_when_due_and_shares_requests(db):
    sim = SimulatedPrices(origin=EVENT - timedelta(days=70))
    sim.shock("SYM", EVENT, 3.0, over=timedelta(minutes=1))
    prices = Prices(sim)
    tracker = make_tracker(db, prices)
    event = TrackedEvent("item1", "tariffs_trade", "wh", "Tariffs", EVENT)
    assert tracker.schedule(event, [asset(delay_minutes=15)]) == 3
    assert tracker.schedule(event, [asset(delay_minutes=15)]) == 0  # idempotent

    # Not due yet: 5m window + 15 min provider delay + settle margin.
    assert run(tracker.process_due(EVENT + timedelta(minutes=15))) == 0
    assert run(tracker.process_due(EVENT + timedelta(minutes=23))) == 1
    assert run(tracker.process_due(EVENT + timedelta(days=2))) == 2
    rows = {r["win"]: r for r in db.query("SELECT * FROM reactions")}
    assert rows["5m"]["status"] == "ok" and rows["5m"]["z"] > 5
    assert rows["1h"]["move"] == pytest.approx(3.0, abs=0.5)
    assert tracker.pending_count() == 0


def test_tracker_retries_then_gives_up(db):
    prices = Prices(SimulatedPrices(origin=EVENT - timedelta(days=70)), fail=True)
    tracker = make_tracker(db, prices, ["5m"])
    tracker.schedule(TrackedEvent("i", "markets", "s", "t", EVENT), [asset()])
    now = EVENT + timedelta(hours=1)
    for _ in range(MAX_ATTEMPTS):
        run(tracker.process_due(now))
        now += timedelta(hours=1)
    assert db.query("SELECT status FROM reactions")[0]["status"] == "failed"


def test_overlapping_events_are_flagged(db):
    sim = SimulatedPrices(origin=EVENT - timedelta(days=70))
    tracker = make_tracker(db, Prices(sim), ["1h"])
    tracker.schedule(TrackedEvent("a", "markets", "s", "first", EVENT), [asset()])
    tracker.schedule(TrackedEvent("b", "markets", "s", "second", EVENT + timedelta(minutes=20)), [asset()])
    tracker.schedule(TrackedEvent("c", "markets", "s", "later", EVENT + timedelta(hours=3)), [asset()])
    run(tracker.process_due(EVENT + timedelta(days=1)))
    flags = {r["item_id"]: r["overlap"] for r in db.query("SELECT item_id, overlap FROM reactions")}
    assert flags == {"a": 1, "b": 1, "c": 0}


# --- statistics -------------------------------------------------------------------------


def seed_reactions(db, rows):
    """rows: (item, event_type, source, z) measured in the 1h window."""
    ReactionTracker(db, ProviderRouter({}), ["1h"])
    for i, (item, etype, source, z) in enumerate(rows):
        db.execute(
            "INSERT INTO reactions (item_id, event_type, source_id, title, event_time, asset_id, asset_label, provider,"
            " symbol, measure, win, due_at, status, move, sigma, z) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item, etype, source, item, (EVENT + timedelta(days=i)).isoformat(), "SPX", "S&P 500", "sim", "^GSPC",
             "pct", "1h", EVENT.isoformat(), "ok", z * 0.3, 0.3, z),
        )


def test_no_adjustment_while_data_is_scarce(db):
    seed_reactions(db, [("a", "tariffs_trade", "wh", 5.0), ("b", "tariffs_trade", "wh", 4.0)])
    stats = ImpactStats(db, windows=["1h"], ttl_seconds=0)
    assert stats.adjustment("tariffs_trade", "wh") == (0, "")


def test_adjustment_grows_with_evidence_and_is_capped(db):
    rows = [(f"t{i}", "tariffs_trade", "wh", 4.0) for i in range(30)]
    rows += [(f"c{i}", "corporate", "cnbc", 0.5) for i in range(30)]
    seed_reactions(db, rows)
    stats = ImpactStats(db, windows=["1h"], max_adjust=15, prior_events=10, ttl_seconds=0)
    up, why = stats.adjustment("tariffs_trade", "wh")
    down, _ = stats.adjustment("corporate", "cnbc")
    assert 0 < up <= 15 and -15 <= down < 0
    assert "tariffs_trade 30/30" in why
    assert stats.adjustment("unseen", "unseen") == (0, "")

    few = ImpactStats(db, windows=["1h"], max_adjust=15, prior_events=1000, ttl_seconds=0)
    assert abs(few.adjustment("tariffs_trade", "wh")[0]) < up  # strong prior: rules dominate


def test_hint_needs_three_events_and_describes_the_move(db):
    seed_reactions(db, [("a", "central_banks", "fed", 3.0), ("b", "central_banks", "fed", -1.0)])
    stats = ImpactStats(db, windows=["5m", "1h"], ttl_seconds=0)
    assert stats.hint("central_banks") is None
    seed_reactions(db, [("c", "central_banks", "fed", 2.0)])
    hint = stats.hint("central_banks")
    assert hint.events == 3 and hint.impactful == 2 and hint.window == "1h"
    assert hint.mean_abs_move == pytest.approx(0.6)
    text = format_history(hint, LABELS["uk"])
    assert "схожі події (3) рухали S&amp;P 500 в середньому на ±0.60% за 1 год" in text
    assert "не прогноз" in text


# --- pipeline and end-to-end simulation ---------------------------------------------------


def test_pipeline_tracks_important_items_and_applies_history(db, rules, prefs):
    seed_reactions(db, [(f"t{i}", "tariffs_trade", "wh", 4.0) for i in range(20)]
                   + [(f"c{i}", "corporate", "x", 0.3) for i in range(20)])
    sim = SimulatedPrices(origin=EVENT - timedelta(days=70))
    tracker = ReactionTracker(db, ProviderRouter({"yahoo": sim, "binance": sim}), WINDOWS)
    stats = ImpactStats(db, windows=WINDOWS, ttl_seconds=0)
    feedback = MarketFeedback(AssetCatalog.load(), tracker, stats)
    pipeline = Pipeline(db, rules, lambda: prefs, market=feedback)
    urgent = raw("Presidential Proclamation imposing a 25% tariff on all imports from the European Union",
                 "Effective immediately.", source="wh", official=True, weight=1.3)
    minor = raw("Regional furniture retailer beats quarterly earnings estimates", source="x")
    alerts, decisions = run(pipeline.process([urgent, minor]))
    assert [a.severity for a in alerts] == [Severity.URGENT]
    assert alerts[0].event_type == "tariffs_trade"
    assert any("market history +" in r for r in decisions[0].reasons)
    tracked = {r["item_id"] for r in db.query("SELECT item_id FROM reactions WHERE status = 'pending'")}
    assert tracked == {alerts[0].item.id}  # the minor item is below "important", not tracked
    assert alerts[0].history is not None
    assert "📈 <b>Раніше</b>" in format_alert(alerts[0], rules)


def test_simulation_separates_real_impact_from_noise(db, rules):
    sim = run(simulate_market(load_scenarios(), rules, AssetCatalog.load(), windows=["5m", "1h", "1d"], repeats=2,
                              db=db))
    snap = sim.feedback.stats.snapshot()
    assert snap.total.measured >= 25
    shocked = [e for e in sim.events if e.shocks]
    calm = [e for e in sim.events if not e.shocks]
    assert shocked and calm
    rows = sim.feedback.tracker.db.query(
        "SELECT title, MAX(ABS(z)) AS z FROM reactions WHERE status = 'ok' AND win = '1h' GROUP BY item_id"
    )
    by_title: dict[str, list[float]] = {}
    for r in rows:
        by_title.setdefault(r["title"], []).append(r["z"])
    shocked_z = [z for e in shocked for z in by_title.get(e.title, [])]
    calm_z = [z for e in calm for z in by_title.get(e.title, [])]
    assert sum(shocked_z) / len(shocked_z) > 1.5 * (sum(calm_z) / len(calm_z))
