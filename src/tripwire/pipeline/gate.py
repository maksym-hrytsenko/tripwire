"""Hard limits for urgent pushes: a daily cap, a minimum interval, one message per event.

Every urgent candidate (crypto or portfolio) passes the gate before it becomes a push:

- **merge**: the same event (same type and entity, or the same type and coins with similar wording) was
  already pushed within `merge_hours`: the new source is appended to that message (edited, no new sound);
- **limited**: the daily cap or the minimum interval is reached, or the same type and entity was pushed within
  14 days (follow-ups and reposts days later): the item stays in the archive as «важливо»;
- **push**: otherwise; the slot is taken at once, so two candidates in one poll cannot both pass.

The state lives in the kv table ("urgent_gate") and survives restarts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..storage.db import Database
from .dedup import similarity

KEY = "urgent_gate"
KEEP = timedelta(days=15)
REPEAT_WINDOW = timedelta(days=14)  # the same type and entity cannot be urgent again within this time


@dataclass
class GateDecision:
    action: str  # push | merge | limited
    reason: str = ""
    target: dict[str, Any] | None = None  # the earlier push a merge goes into


class UrgentGate:
    def __init__(self, db: Database):
        self.db = db

    def _load(self, now: datetime) -> list[dict[str, Any]]:
        sent = self.db.get_json(KEY, [])
        return [r for r in sent if now - datetime.fromisoformat(r["at"]) < KEEP]

    def _save(self, sent: list[dict[str, Any]]) -> None:
        self.db.set_json(KEY, sent)

    def sent_since(self, since: datetime) -> list[dict[str, Any]]:
        return [r for r in self._load(datetime.now(timezone.utc)) if datetime.fromisoformat(r["at"]) >= since]

    def admit(
        self,
        *,
        item_id: str,
        key: str,
        event_type: str,
        coins: list[str],
        tokens: frozenset[str],
        line: str,
        now: datetime,
        daily_limit: int,
        min_interval: timedelta,
        merge_window: timedelta,
    ) -> GateDecision:
        sent = self._load(now)
        record = self._related(sent, key, event_type, coins, tokens, now, merge_window)
        if record is not None:
            record.setdefault("related", []).append(line)
            self._save(sent)
            return GateDecision("merge", "та сама подія вже надіслана", record)
        if any(_same_entity(key, r["key"]) and now - datetime.fromisoformat(r["at"]) < REPEAT_WINDOW for r in sent):
            return GateDecision("limited", "ця подія вже була протягом 14 днів")
        day = [r for r in sent if now - datetime.fromisoformat(r["at"]) < timedelta(hours=24)]
        if len(day) >= daily_limit:
            return GateDecision("limited", f"денний ліміт {daily_limit} вичерпано")
        if sent and now - max(datetime.fromisoformat(r["at"]) for r in sent) < min_interval:
            minutes = int(min_interval.total_seconds() // 60)
            return GateDecision("limited", f"мінімальний інтервал {minutes} хв")
        sent.append({"at": now.isoformat(), "item_id": item_id, "key": key, "event_type": event_type,
                     "coins": coins, "tokens": sorted(tokens), "message_id": None, "text": "", "related": []})
        self._save(sent)
        return GateDecision("push")

    @staticmethod
    def _related(sent, key, event_type, coins, tokens, now, merge_window) -> dict[str, Any] | None:
        if merge_window <= timedelta(0):
            return None
        for record in reversed(sent):
            age = now - datetime.fromisoformat(record["at"])
            if age > merge_window:
                continue
            if _same_entity(key, record["key"]):  # e.g. a withdrawal freeze, then the hack behind it
                return record
            if record["event_type"] != event_type:
                continue
            same_entity = False
            similar = bool(set(coins) & set(record["coins"])) and similarity(tokens, frozenset(record["tokens"])) >= 0.3
            if same_entity or similar:
                return record
        return None

    def merge_if_related(self, *, key: str, event_type: str, coins: list[str], tokens: frozenset[str], line: str,
                         now: datetime, merge_window: timedelta) -> dict[str, Any] | None:
        """A weaker item about an event already pushed (follow-up, confirmation): one more line, no push."""
        sent = self._load(now)
        record = self._related(sent, key, event_type, coins, tokens, now, merge_window)
        if record is not None:
            record.setdefault("related", []).append(line)
            self._save(sent)
        return record

    def attach_message(self, item_id: str, message_id: int | None, text: str) -> None:
        """Called after delivery: the message a later related item will be merged into."""
        sent = self.db.get_json(KEY, [])
        for record in sent:
            if record["item_id"] == item_id:
                record["message_id"], record["text"] = message_id, text
        self._save(sent)

    def relate(self, item_id: str, line: str) -> dict[str, Any] | None:
        """Append another source to an earlier push (a rewrite caught by the title deduplicator)."""
        sent = self.db.get_json(KEY, [])
        for record in sent:
            if record["item_id"] == item_id:
                if line not in record.setdefault("related", []):
                    record["related"].append(line)
                self._save(sent)
                return record
        return None

    def record(self, item_id: str) -> dict[str, Any] | None:
        return next((r for r in self.db.get_json(KEY, []) if r["item_id"] == item_id), None)

    def count_today(self, now: datetime) -> int:
        return sum(1 for r in self._load(now) if now - datetime.fromisoformat(r["at"]) < timedelta(hours=24))


def _same_entity(a: str, b: str) -> bool:
    """Keys are "<type>:<entity>"; the same exchange, issuer or company, whatever the event type."""
    ea, eb = a.split(":", 1)[-1], b.split(":", 1)[-1]
    return ea not in ("", "-") and ea == eb
