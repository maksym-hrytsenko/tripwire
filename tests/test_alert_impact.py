"""Real impact of urgent alerts: measurement after the news, verdicts, the report and its command."""

from datetime import datetime, timedelta, timezone

from conftest import ROOT, run
from tripwire.bot.handlers import BotController
from tripwire.market.alert_impact import AlertImpact, measure
from tripwire.market.prices import Bar
from tripwire.monitoring.metrics import Metrics
from tripwire.storage import PreferencesStore
from tripwire.urgent.filter import UrgentFilter

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def bars(path: list[float], start: datetime = T0 - timedelta(hours=1)) -> list[Bar]:
    """15-minute bars: path[k] is the close of the bar starting at start + 15 min * k."""
    return [Bar(start + timedelta(minutes=15 * k), p) for k, p in enumerate(path)]


def test_instant_jump_that_holds():
    path = [100.0] * 4 + [100.0, 97.0, 94.0, 93.5] + [93.0] * (4 * 24 * 8)
    m = measure(bars(path), T0, T0 + timedelta(days=8), 5.0)
    assert m.verdict == "affected" and m.reaction == "instant" and m.reach_s <= 3600
    assert m.changes["1h"] == -6.5 and m.changes["7d"] == -7.0 and m.outcome == "held"


def test_slow_drift_reaction_and_no_reaction():
    drift = [100.0] * 4 + [100.0 - 0.01 * k for k in range(4 * 24 * 8)]  # -0.96 % a day
    m = measure(bars(drift), T0, T0 + timedelta(days=8), 5.0)
    assert m.verdict == "drift" and m.reaction == "drift" and m.reach_s > 86400
    flat = [100.0] * 4 + [100.0 + (0.5 if k % 2 else -0.5) for k in range(4 * 24 * 8)]
    m = measure(bars(flat), T0, T0 + timedelta(days=8), 5.0)
    assert m.verdict == "not" and m.reaction == "none"
    early = measure(bars(flat[:40]), T0, T0 + timedelta(hours=8), 5.0)
    assert early.verdict == "pending" and "24h" not in early.changes


def test_jump_that_reverts_fully():
    path = [100.0] * 4 + [100.0, 106.0] + [106.0] * 40 + [99.0] * (4 * 24 * 8)
    m = measure(bars(path), T0, T0 + timedelta(days=8), 5.0)
    assert m.verdict == "affected" and m.reaction == "instant" and m.outcome == "full"


class FakeRouter:
    def __init__(self, path):
        self.path = path

    def get(self, name):
        router = self

        class P:
            async def bars(self, symbol, interval, start, end):
                return [b for b in bars(router.path) if start <= b.start <= end]
        return P()


def test_schedule_measure_report_and_command(db, rules):
    path = [100.0] * 4 + [100.0, 94.0] + [94.0] * (4 * 24 * 8)
    now = [T0 + timedelta(hours=2)]
    impact = AlertImpact(db, FakeRouter(path), lambda: {"BTC": 5.0, "ETH": 5.0, "NVDA": 7.0}, clock=lambda: now[0])
    flt = UrgentFilter.load()
    assert impact.schedule(item_id="i1", title="Exchange hacked", url="https://x", event_type="urgent:exchange_hack",
                           label="Злам біржі", sent_at=T0, assets=flt.watched(["BTC", "ETH"])) == 2
    assert run(impact.process_due()) == 2
    rows = impact.rows()
    assert {r["asset"] for r in rows} == {"BTC", "ETH"} and all(r["verdict"] == "affected" for r in rows)
    now[0] = T0 + timedelta(days=8)
    run(impact.process_due())
    final = impact.rows()
    assert all(r["changes"].get("7d") == -6.0 and r["outcome"] == "held" for r in final)
    summary = impact.summary()
    assert summary["alerts"] == 1 and summary["affected"] == 1 and summary["by_type"]["Злам біржі"]["affected"] == 1

    bot = BotController(telegram=None, owner_id=1, prefs=PreferencesStore(db, ROOT / "config" / "profile.example.toml"),
                        db=db, rules=rules, sources=[], metrics=Metrics(), tz="Europe/Kyiv", ai_model=None,
                        ai_budget=0.1, impact=impact)
    reply = run(bot.handle_command("/report all"))
    assert "Сповіщень: 1" in reply.text and "✅ вплинула" in reply.text and "Злам біржі" in reply.text
    assert "BTC (поріг 5 %)" in reply.text and "7д −6.0%" in reply.text
    run(bot.handle_command("/report threshold NVDA 8"))
    assert bot.prefs.current.impact_thresholds["NVDA"] == 8.0
    run(bot.handle_command("/report weekly off"))
    assert bot.prefs.current.impact_weekly is False


def test_alert_without_prices_is_not_counted_as_no_move():
    from tripwire.market.alert_impact import summarize

    rows = [{"item_id": "a", "verdict": "no_data", "label": "Злам біржі", "event_type": "urgent:exchange_hack",
             "max_up": None, "max_down": None},
            {"item_id": "b", "verdict": "not", "label": "Злам біржі", "event_type": "urgent:exchange_hack",
             "max_up": 1.0, "max_down": -2.0},
            {"item_id": "b", "verdict": "no_data", "label": "Злам біржі", "event_type": "urgent:exchange_hack",
             "max_up": None, "max_down": None}]
    s = summarize(rows)
    assert s["no_data"] == 1 and s["not"] == 1 and s["by_type"]["Злам біржі"]["no_data"] == 1
