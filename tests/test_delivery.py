"""Message format and delivery policy (quiet hours, pause, sound)."""

from datetime import datetime, timedelta, timezone

from conftest import run
from tripwire.bot.handlers import sample_alerts
from tripwire.delivery.formatter import format_alert, format_digest
from tripwire.delivery.notifier import Notifier
from tripwire.models import Severity


class FakeSender:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, *, silent=False, **kwargs):
        self.sent.append((chat_id, text, silent))


def at(hour, minute=0):
    # 2026-07-01 is summer time in Kyiv (UTC+3)
    return lambda: datetime(2026, 7, 1, hour, minute, tzinfo=timezone.utc) - timedelta(hours=3)


def notifier(db, rules, prefs, sender, clock):
    return Notifier(sender, 42, rules, lambda: prefs, db, tz="Europe/Kyiv", clock=clock)


def test_format_contains_all_parts(rules):
    urgent = sample_alerts()[0]
    text = format_alert(urgent, rules, lang="uk", tz="Europe/Kyiv")
    assert text.startswith("🔴 ТЕРМІНОВО · Мита й торгівля")
    assert "<b>ТЕСТ: США запровадили" in text
    assert "📊 <b>Вплив</b>: ринки: Акції ЄС, Акції США; валюти: EUR, USD; сектори: Авто" in text
    assert "💼 <b>Для вас</b>" in text
    assert '<a href="https://example.com/test-urgent">' in text
    assert "ще джерел: 2" in text


def test_format_escapes_html(rules):
    alert = sample_alerts()[1]
    alert.headline = "S&P <500> drops"
    alert.item.url = 'https://x.com/?a=1&b="2"'
    text = format_alert(alert, rules)
    assert "S&amp;P &lt;500&gt; drops" in text
    assert 'href="https://x.com/?a=1&amp;b=&quot;2&quot;"' in text


def test_english_labels(rules):
    text = format_alert(sample_alerts()[1], rules, lang="en")
    assert text.startswith("🟠 IMPORTANT · Central banks &amp; rates")


def test_urgent_with_sound_important_silent(db, rules, prefs):
    sender = FakeSender()
    run(notifier(db, rules, prefs, sender, at(12)).deliver(sample_alerts()))
    assert [s[2] for s in sender.sent] == [False, True]
    assert all(s[0] == 42 for s in sender.sent)


def test_quiet_hours_defer_important_and_digest_later(db, rules, prefs):
    prefs.quiet_start, prefs.quiet_end, prefs.urgent_in_quiet = "23:00", "07:30", "sound"
    sender = FakeSender()
    run(notifier(db, rules, prefs, sender, at(2)).deliver(sample_alerts()))
    assert len(sender.sent) == 1 and sender.sent[0][2] is False  # urgent still rings
    assert db.deferred_count() == 1
    assert run(notifier(db, rules, prefs, sender, at(3)).flush_deferred()) == 0  # still quiet
    assert run(notifier(db, rules, prefs, sender, at(8)).flush_deferred()) == 1
    assert "Поки діяли тихі години (1)" in sender.sent[-1][1] and sender.sent[-1][2] is True


def test_quiet_hours_urgent_modes(db, rules, prefs):
    sender = FakeSender()
    prefs.urgent_in_quiet = "silent"
    run(notifier(db, rules, prefs, sender, at(1)).deliver(sample_alerts()[:1]))
    assert sender.sent[-1][2] is True
    prefs.urgent_in_quiet = "hold"
    run(notifier(db, rules, prefs, sender, at(1)).deliver(sample_alerts()[:1]))
    assert len(sender.sent) == 1 and db.deferred_count() == 1


def test_pause_drops_alerts(db, rules, prefs):
    prefs.paused = True
    sender = FakeSender()
    run(notifier(db, rules, prefs, sender, at(12)).deliver(sample_alerts()))
    assert sender.sent == []


def test_quiet_hours_window(prefs):
    prefs.quiet_start, prefs.quiet_end = "23:00", "07:30"
    assert prefs.in_quiet_hours(datetime(2026, 1, 1, 23, 30))
    assert prefs.in_quiet_hours(datetime(2026, 1, 1, 7, 0))
    assert not prefs.in_quiet_hours(datetime(2026, 1, 1, 7, 30))
    prefs.quiet_start, prefs.quiet_end = "13:00", "14:00"
    assert prefs.in_quiet_hours(datetime(2026, 1, 1, 13, 15))
    prefs.quiet_enabled = False
    assert not prefs.in_quiet_hours(datetime(2026, 1, 1, 13, 15))


def test_digest_format():
    text = format_digest(
        [{"headline": "A & B", "url": "https://e.com", "severity": "important", "published_at": "2026-07-01T05:00:00+00:00"}],
        tz="Europe/Kyiv",
    )
    assert "🟠 01.07 08:00 <a href=\"https://e.com\">A &amp; B</a>" in text


def test_severity_mapping(prefs):
    assert prefs.severity_for(80) is Severity.URGENT
    assert prefs.severity_for(55) is Severity.IMPORTANT
    assert prefs.severity_for(54) is Severity.INFO


def test_news_off_drops_alerts_and_held_news(db, rules, prefs):
    prefs.quiet_start, prefs.quiet_end = "23:00", "07:30"
    sender = FakeSender()
    run(notifier(db, rules, prefs, sender, at(2)).deliver(sample_alerts()))  # important held for the morning
    assert db.deferred_count() == 1
    prefs.news_enabled = False
    sent = len(sender.sent)
    run(notifier(db, rules, prefs, sender, at(12)).deliver(sample_alerts()))
    assert run(notifier(db, rules, prefs, sender, at(12)).flush_deferred()) == 0
    assert len(sender.sent) == sent and db.deferred_count() == 0  # nothing new, held news dropped
    run(notifier(db, rules, prefs, sender, at(12)).send_text("💸 report"))
    assert sender.sent[-1][1] == "💸 report"  # service messages still come
