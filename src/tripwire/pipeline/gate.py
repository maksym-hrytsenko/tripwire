"""One message per event: deduplication and merging of urgent pushes (no caps, no intervals).

Every urgent candidate (market event or portfolio catastrophe) passes the gate:

- **merge**: the same event was already pushed within `merge_hours`: the same type and entity (two sources
  about one Fed cut), the same entity with similar wording (a withdrawal freeze, then the hack behind it),
  the same type and assets with similar wording, or the same type and assets within 30 minutes (a burst:
  the country-by-country lines of one tariff announcement). The new source is appended to that message (edited, no sound);
- **push**: otherwise. A crisis with many different events gives many pushes: there is no daily cap and no
  minimum interval (the user's decision; the reverse study showed that real movers come in bursts).

The state lives in the kv table ("urgent_gate") and survives restarts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..storage.db import Database
from .dedup import similarity

KEY = "urgent_gate"
KEEP = timedelta(days=3)  # longer than any merge window
SIMILAR = 0.3  # token similarity that makes two headlines one event
BURST = timedelta(minutes=30)  # the same type for the same assets within this time: one evolving event


@dataclass
class GateDecision:
    action: str  # push | merge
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
        merge_window: timedelta,
    ) -> GateDecision:
        sent = self._load(now)
        record = self._related(sent, key, event_type, coins, tokens, now, merge_window)
        if record is not None:
            record.setdefault("related", []).append(line)
            self._save(sent)
            return GateDecision("merge", "та сама подія вже надіслана", record)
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
            similar = similarity(tokens, frozenset(record["tokens"]))
            if record["key"] == key and _same_entity(key, record["key"]):
                return record  # same type and entity: two sources about one event
            if _same_entity(key, record["key"]) and similar >= SIMILAR / 2:
                return record  # e.g. a withdrawal freeze, then the hack behind it
            if record["event_type"] == event_type and set(coins) & set(record["coins"]) and similar >= SIMILAR:
                return record
            if record["event_type"] == event_type and age <= BURST and set(coins) & set(record["coins"]):
                return record  # a burst: "20% on the EU", "34% on China"... minutes after "reciprocal tariffs"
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
