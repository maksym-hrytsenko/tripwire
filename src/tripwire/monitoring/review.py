"""Quarterly reminder to review the urgent filter, with what the live analytics measured in the quarter.

The bot does not import the analytics package: it only reads the analytics database (data/analytics.db,
analytics/update.py writes it), read-only, when the reminder is due (1 January, April, July, October).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KEY = "review:last_quarter"


def due_quarter(today: date, last: str | None) -> str | None:
    """'2027Q1' on the first days of a quarter if not reminded for it yet."""
    if today.month not in (1, 4, 7, 10) or today.day > 7:
        return None
    quarter = f"{today.year}Q{(today.month - 1) // 3 + 1}"
    return None if last == quarter else quarter


def quarter_stats(analytics_db: Path, now: datetime) -> dict[str, int] | None:
    if not analytics_db.is_file():
        return None
    since = int((now - timedelta(days=91)).timestamp())
    conn = sqlite3.connect(f"file:{analytics_db}?mode=ro", uri=True, timeout=5)
    try:
        rows = conn.execute("SELECT confidence, category, bot FROM events WHERE onset >= ?", (since,)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    stats = {"moves": len(rows), "explained": 0, "would_push": 0, "sent": 0, "missed_explained": 0}
    for confidence, category, bot in rows:
        decision = json.loads(bot or "{}")
        explained = confidence != "none" and bool(category)
        stats["explained"] += explained
        stats["would_push"] += bool(decision.get("push"))
        stats["sent"] += bool(decision.get("sent"))
        stats["missed_explained"] += explained and not decision.get("push")
    return stats


def review_text(quarter: str, stats: dict[str, int] | None) -> str:
    lines = [f"🗓 <b>Перегляд фільтра термінових ({quarter})</b>",
             "Раз на квартал правила й зразки варто перевірити на свіжих даних, інакше вони старіють: "
             "<code>make study-refresh</code> на комп'ютері з даними дослідження (docs/URGENT_STUDY.md)."]
    if stats:
        lines.append(
            f"\nЗа останні 3 місяці: різких рухів {stats['moves']}, з новиною-причиною {stats['explained']}, "
            f"фільтр визнав би терміновими {stats['would_push']}, бот надіслав {stats['sent']}. "
            f"Пропусків із відомою причиною: {stats['missed_explained']} (їх видно в /analytics, фільтр «Пропустив»).")
    return "\n".join(lines)


def check(db, analytics_db: Path, now: datetime | None = None) -> str | None:
    """The reminder text when one is due (and marks the quarter as reminded), else None."""
    now = now or datetime.now(timezone.utc)
    quarter = due_quarter(now.date(), db.get_json(KEY))
    if quarter is None:
        return None
    db.set_json(KEY, quarter)
    return review_text(quarter, quarter_stats(analytics_db, now))
