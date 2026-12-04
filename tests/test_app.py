"""Smoke test: the whole App wired together in simulation mode, Telegram replaced by a fake."""

from conftest import ROOT, run
from tripwire.app import App
from tripwire.config import load_settings
from tripwire.sources.simulator import SimulatorSource, load_scenarios


class FakeSender:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, *, silent=False, **kwargs):
        self.sent.append((text, silent))


def test_app_processes_simulated_news(tmp_path, monkeypatch):
    monkeypatch.setattr("tripwire.delivery.notifier.MIN_INTERVAL", 0.0)
    settings = load_settings(
        {
            "TELEGRAM_BOT_TOKEN": "000:fake",
            "TELEGRAM_OWNER_ID": "1",
            "DATA_DIR": str(tmp_path),
            "PROFILE_FILE": str(ROOT / "config" / "profile.example.toml"),
            "SIMULATION": "true",
            "PORTFOLIO_FILE": str(ROOT / "config" / "portfolio.example.toml"),
        }
    )
    app = App(settings)
    sender = FakeSender()
    app.notifier.sender = sender
    app.prefs.update(lambda p: setattr(p, "quiet_enabled", False))
    app.prefs.update(lambda p: setattr(p, "portfolio_quiet_enabled", False))
    source = SimulatorSource(load_scenarios(), per_tick=100, interval=10)
    source.info = type(source.info)(**{**source.info.__dict__, "interval": 0.01})

    async def go():
        await app.poll_source(source)
        await app.http.aclose()
        await app.tg_http.aclose()

    run(go())
    # Only urgent market events arrive by themselves, with sound, and without caps: every scenario of an urgent
    # kind is sent (rewrites of the same event are merged). General and portfolio news (Microsoft inside the ETF,
    # Apple guidance, Alphabet 8-K) are "important" and archived.
    urgent = [s for s in load_scenarios() if s.expect == "urgent"]
    assert 1 < len(sender.sent) <= len(urgent)
    assert all(not silent for _, silent in sender.sent)
    assert "🎯 Чому терміново" in sender.sent[0][0]
    archived = app.db.query("SELECT COUNT(*) FROM items WHERE portfolio = 1 AND notified_at IS NULL")[0][0]
    assert archived >= 3
    assert app.market.tracker.pending_count() > 0
    ok, details = app.health_status()
    assert details["db"] is True and details["source_last_ok_seconds"] is not None
    metrics = app.metrics.render()
    assert "tripwire_alerts_urgent_total" in metrics and "rate_limited" not in metrics
    app.db.close()


def test_weekly_costs_report_once_a_week(tmp_path, monkeypatch):
    from datetime import datetime

    monkeypatch.setattr("tripwire.delivery.notifier.MIN_INTERVAL", 0.0)
    settings = load_settings({"TELEGRAM_BOT_TOKEN": "000:fake", "TELEGRAM_OWNER_ID": "1", "DATA_DIR": str(tmp_path),
                              "PROFILE_FILE": str(ROOT / "config" / "profile.example.toml"), "SIMULATION": "true"})
    app = App(settings)
    sender = FakeSender()
    app.notifier.sender = sender
    now = datetime.now()
    app.prefs.update(lambda p: setattr(p, "cost_weekly_day", (now.weekday() + 1) % 7))
    run(app.costs_weekly())
    assert sender.sent == []  # not today
    app.prefs.update(lambda p: (setattr(p, "cost_weekly_day", now.weekday()), setattr(p, "cost_weekly_time", "00:00")))
    run(app.costs_weekly())
    run(app.costs_weekly())
    assert len(sender.sent) == 1 and "Витрати на ШІ за тиждень" in sender.sent[0][0] and sender.sent[0][1] is True

    async def close():
        await app.http.aclose()
        await app.tg_http.aclose()

    run(close())
    app.db.close()
