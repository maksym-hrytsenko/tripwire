"""End-to-end pipeline behaviour with an in-memory database."""

from datetime import datetime, timedelta, timezone

from conftest import raw, run
from tripwire.models import Affects, AiResult, Severity
from tripwire.pipeline.pipeline import Pipeline
from tripwire.pipeline.dedup import Deduplicator
from tripwire.urgent.filter import UrgentFilter

# A general headline that scores high by the rules: archived as «важливо», never pushed by itself.
URGENT = raw("National Bank of Ukraine raises key policy rate to 17%, tightens hryvnia FX rules", source="tg_nbu",
             official=True, weight=1.3)
# A market event that is pushed (docs/URGENT_STUDY.md).
CRYPTO = raw("BREAKING: Kraken halts all withdrawals and files for bankruptcy", source="coindesk")
FILTER = UrgentFilter.load()


def make(db, rules, prefs, **kw):
    kw.setdefault("urgent", FILTER)
    prefs.urgent_event_threshold = 75
    return Pipeline(db, rules, lambda: prefs, **kw)


def test_seed_records_without_alerting(db, rules, prefs):
    pipeline = make(db, rules, prefs)
    alerts, decisions = run(pipeline.process([URGENT], seed=True))
    assert alerts == []
    assert decisions[0].outcome == "seed"
    # the same item later is a known duplicate, not a new alert
    alerts, _ = run(pipeline.process([URGENT]))
    assert alerts == []


def test_general_news_are_never_pushed(db, rules, prefs):
    alerts, decisions = run(make(db, rules, prefs).process([URGENT]))
    assert alerts == [] and decisions[0].outcome == "below_threshold"
    assert decisions[0].severity is Severity.IMPORTANT and decisions[0].score >= prefs.urgent_threshold


def test_urgent_alert_and_same_event_suppressed(db, rules, prefs):
    pipeline = make(db, rules, prefs)
    rewrite = raw("Kraken halts all withdrawals, files for bankruptcy", source="cnbc")
    alerts, decisions = run(pipeline.process([CRYPTO, rewrite]))
    assert [a.severity for a in alerts] == [Severity.URGENT, Severity.URGENT]
    assert alerts[1].merge_into is not None  # appended to the first message, no new notification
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
    run(make(db, rules, prefs).process([CRYPTO]))
    fresh = make(db, rules, prefs, dedup=Deduplicator())
    rewrite = raw("Kraken halts all withdrawals, files for bankruptcy", source="cnbc")
    alerts, decisions = run(fresh.process([rewrite]))
    assert decisions[0].outcome == "same_event" and all(a.merge_into for a in alerts)


class FakeAi:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def assess(self, item, rules, prefs, cluster_sources=1):
        self.calls += 1
        return self.result

    async def verify_urgent(self, item, label, assets, prefs):
        self.calls += 1
        return None  # level 3 has its own tests (test_urgent.py)


def ai_result(importance, severity="important"):
    return AiResult(
        importance=importance, severity=severity, headline="Заголовок українською", summary="Суть події.",
        topics=["tariffs_trade"], affects=Affects(currencies=["EUR"]), profile_impact="Впливає на EUR.",
    )


def test_ai_result_is_blended_and_used_for_text(db, rules, prefs):
    ai = FakeAi(ai_result(90, "urgent"))
    _, decisions = run(make(db, rules, prefs, ai=ai).process([URGENT]))
    assert ai.calls == 1 and decisions[0].score == round(0.75 * 90 + 0.25 * 100)
    alert = run(make(db, rules, prefs, ai=ai).process([raw("Central bank of Atlantis cuts rates", source="x")]))
    general = run(make(db, rules, prefs, ai=ai).process([URGENT]))
    assert ai.calls >= 1
    # an urgent candidate goes to the level-3 check instead of the general summary
    alerts, _ = run(make(db, rules, prefs, ai=ai).process([CRYPTO]))
    assert alerts[0].severity is Severity.URGENT


def test_ai_can_veto_noise(db, rules, prefs):
    ai = FakeAi(ai_result(5, "ignore"))
    alerts, decisions = run(make(db, rules, prefs, ai=ai).process([URGENT]))
    assert alerts == [] and decisions[0].outcome == "below_threshold"


def test_ai_skipped_for_low_rule_scores(db, rules, prefs):
    ai = FakeAi(ai_result(99, "urgent"))
    run(make(db, rules, prefs, ai=ai, ai_min_rule_score=30).process([raw("Local bakery wins award")]))
    assert ai.calls == 0


def test_ai_failure_falls_back_to_rules(db, rules, prefs):
    alerts, _ = run(make(db, rules, prefs, ai=FakeAi(None)).process([CRYPTO]))
    assert alerts[0].severity is Severity.URGENT and alerts[0].original_language
