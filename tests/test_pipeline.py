"""End-to-end pipeline behaviour with an in-memory database."""

from datetime import datetime, timedelta, timezone

from conftest import raw, run
from tripwire.models import Affects, AiResult, Severity
from tripwire.pipeline.pipeline import Pipeline
from tripwire.pipeline.dedup import Deduplicator

URGENT = raw("Presidential Proclamation imposing a 25% tariff on all imports from the European Union",
             "Effective immediately.", source="wh", official=True, weight=1.3)


def make(db, rules, prefs, **kw):
    return Pipeline(db, rules, lambda: prefs, **kw)


def test_seed_records_without_alerting(db, rules, prefs):
    pipeline = make(db, rules, prefs)
    alerts, decisions = run(pipeline.process([URGENT], seed=True))
    assert alerts == []
    assert decisions[0].outcome == "seed"
    # the same item later is a known duplicate, not a new alert
    alerts, _ = run(pipeline.process([URGENT]))
    assert alerts == []


def test_urgent_alert_and_same_event_suppressed(db, rules, prefs):
    pipeline = make(db, rules, prefs)
    rewrite = raw("Trump imposes 25% tariff on all EU imports effective immediately", source="cnbc")
    alerts, decisions = run(pipeline.process([URGENT, rewrite]))
    assert [a.severity for a in alerts] == [Severity.URGENT]
    assert decisions[1].outcome == "same_event"
    assert db.recent_alerts()[0]["severity"] == "urgent"


def test_stale_items_are_not_alerted(db, rules, prefs):
    old = raw("Fed fires chair in emergency meeting", published=datetime.now(timezone.utc) - timedelta(hours=10))
    alerts, decisions = run(make(db, rules, prefs).process([old]))
    assert alerts == [] and decisions[0].outcome == "stale"


def test_disabled_topic_is_filtered(db, rules, prefs):
    prefs.topics_disabled = ["corporate"]
    prefs.keywords, prefs.assets, prefs.regions = [], [], []
    item = raw("Microsoft agrees to acquire chipmaker in $120 billion takeover")
    alerts, decisions = run(make(db, rules, prefs).process([item]))
    assert alerts == [] and decisions[0].outcome == "filtered"


def test_restart_keeps_dedup_window(db, rules, prefs):
    run(make(db, rules, prefs).process([URGENT]))
    fresh = make(db, rules, prefs, dedup=Deduplicator())
    rewrite = raw("Trump imposes 25% tariff on all EU imports effective immediately", source="cnbc")
    alerts, decisions = run(fresh.process([rewrite]))
    assert alerts == [] and decisions[0].outcome == "same_event"


class FakeAi:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def assess(self, item, rules, prefs, cluster_sources=1):
        self.calls += 1
        return self.result


def ai_result(importance, severity="important"):
    return AiResult(
        importance=importance, severity=severity, headline="Заголовок українською", summary="Суть події.",
        topics=["tariffs_trade"], affects=Affects(currencies=["EUR"]), profile_impact="Впливає на EUR.",
    )


def test_ai_result_is_blended_and_used_for_text(db, rules, prefs):
    ai = FakeAi(ai_result(90, "urgent"))
    alerts, _ = run(make(db, rules, prefs, ai=ai).process([URGENT]))
    assert ai.calls == 1
    alert = alerts[0]
    assert alert.headline == "Заголовок українською"
    assert alert.original_language is False
    assert alert.score == round(0.75 * 90 + 0.25 * 100)


def test_ai_can_veto_noise(db, rules, prefs):
    ai = FakeAi(ai_result(5, "ignore"))
    alerts, decisions = run(make(db, rules, prefs, ai=ai).process([URGENT]))
    assert alerts == [] and decisions[0].outcome == "below_threshold"


def test_ai_skipped_for_low_rule_scores(db, rules, prefs):
    ai = FakeAi(ai_result(99, "urgent"))
    run(make(db, rules, prefs, ai=ai, ai_min_rule_score=30).process([raw("Local bakery wins award")]))
    assert ai.calls == 0


def test_ai_failure_falls_back_to_rules(db, rules, prefs):
    alerts, _ = run(make(db, rules, prefs, ai=FakeAi(None)).process([URGENT]))
    assert alerts[0].severity is Severity.URGENT and alerts[0].original_language
