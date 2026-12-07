"""Monthly reminder to send the broker statement.

Default schedule (both days and the time are settings): the first reminder on the 6th, a repeat on
the 10th if no statement arrived since the 1st, then at most weekly (17th, 24th…) up to
`max_per_month` messages in total. A successful import in the month cancels the rest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..preferences import Preferences, parse_hhmm


@dataclass
class ReminderState:
    month: str = ""  # YYYY-MM
    sent: tuple[str, ...] = ()  # ISO dates already reminded this month

    def to_dict(self) -> dict:
        return {"month": self.month, "sent": list(self.sent)}

    @classmethod
    def from_dict(cls, d: dict | None) -> "ReminderState":
        d = d or {}
        return cls(d.get("month", ""), tuple(d.get("sent", [])))


def schedule(prefs: Preferences, month_start: date) -> list[date]:
    days = [prefs.report_reminder_day, prefs.report_reminder_repeat_day]
    last = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    nxt = prefs.report_reminder_repeat_day + 7
    while nxt <= last.day:
        days.append(nxt)
        nxt += 7
    out = sorted({month_start.replace(day=min(d, last.day)) for d in days})
    return out[: prefs.report_reminder_max]


def due(prefs: Preferences, now_local: datetime, last_import_local: datetime | None,
        state: ReminderState, *, incomplete: bool = False) -> tuple[str | None, ReminderState]:
    """("first" | "repeat" | None, new state). Only the latest missed slot is sent, never a backlog.
    `incomplete`: older statements are missing, so this month's import does not end the reminders."""
    month_start = now_local.date().replace(day=1)
    month = month_start.strftime("%Y-%m")
    if state.month != month:
        state = ReminderState(month)
    if not prefs.report_reminder_enabled:
        return None, state
    if not incomplete and last_import_local is not None and last_import_local.date() >= month_start:
        return None, state
    if now_local.time() < parse_hhmm(prefs.report_reminder_time):
        return None, state
    slots = [d for d in schedule(prefs, month_start) if d <= now_local.date()]
    if not slots or slots[-1].isoformat() in state.sent:
        return None, state
    kind = "first" if not state.sent else "repeat"
    return kind, ReminderState(month, (*state.sent, slots[-1].isoformat()))


def requested_period(today: date, covered_until: date | None = None, *, incomplete: bool = False) -> tuple[date | None, date]:
    """What to export (overlaps are fine). The start is None, "since the account was opened", when nothing was
    imported yet or older purchases are missing; otherwise the 1st of the previous month, or the last covered day
    if months were skipped."""
    if covered_until is None or incomplete:
        return None, today
    first_this = today.replace(day=1)
    first_prev = (first_this - timedelta(days=1)).replace(day=1)
    return min(first_prev, covered_until), today
