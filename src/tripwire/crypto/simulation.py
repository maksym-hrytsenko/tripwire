"""Offline simulation of the urgent filter: a timeline of events through the real pipeline and gate.

`tripwire simulate-urgent` (and tests) feed data/urgent_scenarios.json through Pipeline with a fake clock,
so the daily cap, the minimum interval, deduplication and merging work as in the bot, without network.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path

from ..models import RawItem
from ..pipeline.pipeline import Pipeline
from ..pipeline.rules import RuleBook
from ..preferences import Preferences
from ..storage.db import Database
from .events import CryptoClassifier

START = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)


@dataclass
class Step:
    minutes: int
    title: str
    source: str
    official: bool
    expect: str  # push | merge | limited | archive


@dataclass
class StepResult:
    step: Step
    at: datetime
    outcome: str  # push | merge | limited | archive
    score: int
    event_type: str
    reasons: list[str]

    @property
    def ok(self) -> bool:
        return self.outcome == self.step.expect


def load_steps(path: Path | None = None) -> list[Step]:
    if path is None:
        text = resources.files("tripwire.data").joinpath("urgent_scenarios.json").read_text(encoding="utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    return [Step(int(r["minutes"]), r["title"], r.get("source", "sim"), bool(r.get("official", False)),
                 r.get("expect", "archive")) for r in json.loads(text)]


async def simulate(steps: list[Step], prefs: Preferences, *, db: Database | None = None,
                   classifier: CryptoClassifier | None = None) -> list[StepResult]:
    own_db = db is None
    db = db or Database(":memory:")
    clock = {"now": START}
    prefs.quiet_enabled = False
    pipeline = Pipeline(db, RuleBook.load(), lambda: prefs, crypto=classifier or CryptoClassifier.load(),
                        clock=lambda: clock["now"])
    results = []
    for i, step in enumerate(sorted(steps, key=lambda s: s.minutes)):
        clock["now"] = START + timedelta(minutes=step.minutes)
        item = RawItem(source_id=step.source, source_name=step.source, title=step.title,
                       url=f"https://example.com/urgent/{i}", published_at=clock["now"], external_id=f"u{i}",
                       official=step.official, weight=1.3 if step.official else 1.0)
        alerts, decisions = await pipeline.process([item])
        if not decisions:
            continue
        d = decisions[0]
        outcome = {"alert": "push", "merged": "merge", "rate_limited": "limited"}.get(d.outcome, "archive")
        if d.outcome == "same_event":
            outcome = "merge"
        row = db.query("SELECT event_type FROM items WHERE id = ?", (d.item_id,))
        results.append(StepResult(step, clock["now"], outcome, d.score, row[0]["event_type"] if row else "",
                                  d.reasons))
    if own_db:
        db.close()
    return results
