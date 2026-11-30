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
    # the example profile is in minimal mode: only urgent alerts, all with sound, plus silent portfolio
    # alerts (Microsoft inside the ETF of config/portfolio.example.toml, Apple guidance, Alphabet 8-K)
    assert len(sender.sent) == 11
    loud = [text for text, silent in sender.sent if not silent]
    quiet = [text for text, silent in sender.sent if silent]
    assert len(loud) == 8
    assert len(quiet) == 3 and all("💼 <b>Ваш портфель</b>" in q for q in quiet)
    assert any("MSFT (у VUAA: 6.5% фонду" in q for q in quiet)
    assert app.market.tracker.pending_count() > 0
    ok, details = app.health_status()
    assert details["db"] is True and details["source_last_ok_seconds"] is not None
    assert "tripwire_alerts_urgent_total 8" in app.metrics.render()
    app.db.close()
