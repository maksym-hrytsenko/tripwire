"""/digest: scheduled news digests (docs/NEWS.md). A digest is a time, days, and the /news filter it shows.

    /digest                          the digests and how to add one
    /digest add 08:00 [weekdays|weekly] [portfolio] [all]   daily (or Mon-Fri, or Mondays) at 08:00 local time
    /digest remove 1 · /digest now 1

It reuses the news archive (one row per event, levels, portfolio filter, the "Далі" pages and translation), so no
new requests to sources and no model call: a summary by the model was left out, see docs/ROADMAP.md.
"""

from __future__ import annotations

import html
import re
from datetime import datetime
from typing import TYPE_CHECKING

from ..news.archive import NewsFilter
from . import texts

if TYPE_CHECKING:
    from .handlers import Reply

DAYS = {"daily": "щодня", "weekdays": "у будні", "weekly": "щопонеділка"}
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def describe(d: dict) -> str:
    what = ("усі новини" if d.get("level") == "a" else "важливе й термінове") + (", лише портфель" if d.get("portfolio") else "")
    return f"{d['time']} {DAYS.get(d.get('days', 'daily'), 'щодня')}: {what}"


def due(d: dict, now: datetime) -> bool:
    """Due at or after its time on a matching day, once a day (now in the owner's zone)."""
    days = d.get("days", "daily")
    if days == "weekdays" and now.weekday() >= 5 or days == "weekly" and now.weekday() != 0:
        return False
    return now.strftime("%H:%M") >= d["time"] and d.get("last") != now.date().isoformat()


def digest_filter(d: dict) -> NewsFilter:
    return NewsFilter(period="w" if d.get("days") == "weekly" else "h", level=d.get("level", "i"),
                      portfolio=bool(d.get("portfolio")))


class DigestCommands:
    def cmd_digest(self, args: str) -> "Reply":
        from .handlers import Reply

        if getattr(self, "news", None) is None:
            return Reply("Архів новин недоступний.")
        parts = args.lower().split()
        digests = list(self.prefs.current.digests)
        if parts and parts[0] in ("add", "додати"):
            rest = parts[1:]
            if not rest or not _TIME.match(rest[0]):
                raise ValueError("Формат: /digest add 08:00 [weekdays|weekly] [portfolio] [all]")
            h, m = rest[0].split(":")
            d = {"time": f"{int(h):02d}:{m}", "days": next((x for x in rest[1:] if x in DAYS), "daily"),
                 "portfolio": "portfolio" in rest, "level": "a" if "all" in rest else "i", "last": ""}
            if len(digests) >= 5:
                raise ValueError("не більше 5 добірок")
            self.prefs.update(lambda p: p.digests.append(d))
            return Reply(f"{texts.SAVED} Добірка: {html.escape(describe(d))}. Перегляд зараз: /digest now {len(digests) + 1}")
        if parts and parts[0] in ("remove", "прибрати", "now", "зараз"):
            if len(parts) < 2 or not parts[1].isdigit() or not 1 <= int(parts[1]) <= len(digests):
                raise ValueError(f"номер добірки від 1 до {len(digests)}" if digests else "добірок ще немає")
            n = int(parts[1]) - 1
            if parts[0] in ("now", "зараз"):
                return self.news_page(digest_filter(digests[n]))
            self.prefs.update(lambda p: p.digests.pop(n))
            return Reply(f"{texts.SAVED} Добірку прибрано.")
        lines = ["<b>🗞 Добірки новин за розкладом</b>"]
        lines += [f"{i + 1}. {html.escape(describe(d))}" for i, d in enumerate(digests)] or ["Добірок ще немає."]
        lines.append("\n" + texts.DIGEST_USAGE)
        keyboard = [[(f"▶️ {i + 1}", f"cmd:digest now {i + 1}"), (f"✖ {i + 1}", f"cmd:digest remove {i + 1}")]
                    for i in range(len(digests))]
        return Reply("\n".join(lines), keyboard or None)
