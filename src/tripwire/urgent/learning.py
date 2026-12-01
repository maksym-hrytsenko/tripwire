"""More level-2 exemplars from live feedback: headlines after which the bot itself measured a sharp move.

The market tracker (market/tracker.py) measures the reaction of BTC, ETH and the stocks of the urgent assets
after news. A headline becomes a candidate exemplar when

- a watched asset moved by |z| >= LEARN_Z in one of the measured windows after it, and
- the rules (level 1) give it an urgent event type, so the exemplar has a type and cannot widen the filter to
  topics the study found harmless.

Candidates are only proposed: the owner adds them with `/urgent learn` (one tap each), and they live in the bot's
database next to the study's exemplars (data/urgent_exemplars.json), which stay unchanged. From a few hundred
exemplars it is worth trying embeddings instead of TF-IDF (docs/URGENT_STUDY.md, needs a server with >= 2 GB RAM).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from .similarity import Exemplar

if TYPE_CHECKING:
    from ..storage.db import Database
    from .filter import UrgentFilter

KEY = "urgent:live_exemplars"
REJECTED_KEY = "urgent:rejected_exemplars"
LEARN_Z = 3.0
DAYS = 90


@dataclass(frozen=True)
class Candidate:
    item_id: str
    title: str
    type: str
    group: str
    asset: str
    z: float
    move: float
    when: str  # UTC date


def _asset_group(asset_id: str) -> tuple[str, str] | None:
    """Reaction asset ids: BTC, ETH, or T:<ticker> for a company's own stock."""
    if asset_id in ("BTC", "ETH"):
        return asset_id, "crypto"
    if asset_id.startswith("T:"):
        return asset_id[2:], "nvda" if asset_id == "T:NVDA" else "stock"
    return None


def learned(db: "Database") -> list[dict]:
    return db.get_json(KEY, [])


def candidates(db: "Database", flt: "UrgentFilter", watched: list[str], *, z_min: float = LEARN_Z,
               days: int = DAYS, now: datetime | None = None) -> list[Candidate]:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    try:
        rows = db.query(
            "SELECT item_id, title, event_time, asset_id, z, move FROM reactions "
            "WHERE status = 'ok' AND z IS NOT NULL AND ABS(z) >= ? AND event_time >= ? ORDER BY ABS(z) DESC",
            (z_min, since))
    except Exception:  # the market feedback is off: no reactions table
        return []
    known = {e.title for e in (flt.index.exemplars if flt.index is not None else [])}
    known |= {e["title"] for e in learned(db)} | set(db.get_json(REJECTED_KEY, []))
    assets = flt.watched(watched)
    out: dict[str, Candidate] = {}
    for item_id, title, event_time, asset_id, z, move in rows:
        hit = _asset_group(asset_id)
        if hit is None or hit[0] not in {a.symbol for a in assets} or title in known or item_id in out:
            continue
        signal = flt.classifier.classify(title, assets)
        if signal is None or not signal.type.urgent:
            continue
        out[item_id] = Candidate(item_id, title, signal.type.id, hit[1], hit[0], round(float(z), 1),
                                 round(abs(float(move or 0.0)), 2), event_time[:10])
    return list(out.values())


def add(db: "Database", flt: "UrgentFilter", candidate: Candidate) -> None:
    entries = learned(db)
    if any(e["title"] == candidate.title for e in entries):
        return
    entries.append({**asdict(candidate), "added": datetime.now(timezone.utc).date().isoformat()})
    db.set_json(KEY, entries)
    if flt.index is not None:
        flt.index.add([exemplar(entries[-1])])


def reject(db: "Database", title: str) -> None:
    rejected = db.get_json(REJECTED_KEY, [])
    if title not in rejected:
        db.set_json(REJECTED_KEY, (rejected + [title])[-500:])


def remove(db: "Database", flt: "UrgentFilter", index: int) -> dict | None:
    entries = learned(db)
    if not 0 <= index < len(entries):
        return None
    gone = entries.pop(index)
    db.set_json(KEY, entries)
    if flt.index is not None:
        flt.index.remove_title(gone["title"])
    return gone


def exemplar(entry: dict) -> Exemplar:
    return Exemplar(entry["title"], entry["type"], entry.get("group", "market"), float(entry.get("move", 0.0)),
                    entry.get("when", ""))


def attach(db: "Database", flt: "UrgentFilter") -> int:
    """Adds the owner's live exemplars to the filter's index at start."""
    if flt.index is None:
        return 0
    entries = learned(db)
    flt.index.add([exemplar(e) for e in entries])
    return len(entries)
