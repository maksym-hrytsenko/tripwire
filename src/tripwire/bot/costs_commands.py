"""/costs: how many tokens the AI spent and what it cost (data/usage.jsonl), on request and once a week."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..monitoring import usage as usage_log
from . import texts

PERIODS = {"week": (7, "за тиждень"), "month": (30, "за 30 днів")}
DAYS = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]
FEATURES = {
    "assess": "оцінка новин",
    "assess_headline": "оцінка новин (заголовки)",
    "verify_urgent": "перевірка термінових",
    "translate": "переклад",
    "translate_full": "повний переклад",
}


def _num(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _usd(value: float) -> str:
    return f"${value:.2f}" if value >= 1 else f"${value:.3f}"  # Haiku cents would all read $0.00


def _calls(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        word = "запит"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "запити"
    else:
        word = "запитів"
    return f"{_num(n)} {word}"


def costs_text(summary: usage_log.Summary, label: str, since: datetime, until: datetime, *, tz: str) -> str:
    zone = ZoneInfo(tz)
    period = f"{since.astimezone(zone):%d.%m}–{until.astimezone(zone):%d.%m}"
    t = summary.total
    lines = [f"<b>💸 Витрати на ШІ {label}</b> ({period})"]
    if t.calls == 0:
        lines.append("Платних запитів не було: $0.")
    else:
        lines += [
            f"Запитів: {_num(t.calls)}",
            f"Токени: {_num(t.input_tokens)} на вході · {_num(t.output_tokens)} на виході"
            + (f" · {_num(t.cache_tokens)} кеш" if t.cache_tokens else ""),
            f"Гроші: <b>≈ {_usd(t.cost_usd)}</b>",
            "",
            "<b>На що пішло</b>",
        ]
        for feature, f in sorted(summary.by_feature.items(), key=lambda kv: -kv[1].cost_usd):
            tokens = f.input_tokens + f.output_tokens
            lines.append(f"• {FEATURES.get(feature, feature)}: {_calls(f.calls)}, {_num(tokens)} токенів, "
                         f"{_usd(f.cost_usd)}")
    if summary.first is None or summary.first > since:
        start = f"з {summary.first.astimezone(zone):%d.%m}" if summary.first else "лише з цієї версії бота"
        lines.append(f"\nОблік ведеться {start}, тож період може бути неповним.")
    lines.append("\n" + texts.COSTS_FOOTER)
    return "\n".join(lines)


class CostsCommands:
    def costs_report(self, key: str = "week", until: datetime | None = None) -> str:
        days, label = PERIODS[key]
        until = until or datetime.now(timezone.utc)
        since = until - timedelta(days=days)
        return costs_text(usage_log.summarize(usage_log.path(), since, until), label, since, until, tz=self.tz)

    def cmd_costs(self, args: str):
        from .handlers import Reply

        parts = args.lower().split()
        if parts and parts[0] in ("weekly", "щотижня"):
            if len(parts) < 2 or parts[1] not in ("on", "off"):
                raise ValueError("Формат: /costs weekly on|off")
            self.prefs.update(lambda p: setattr(p, "cost_weekly", parts[1] == "on"))
            p = self.prefs.current
            return Reply(texts.SAVED + (f" Звіт про витрати щотижня в {DAYS[p.cost_weekly_day]} о {p.cost_weekly_time}."
                                        if p.cost_weekly else " Щотижневий звіт про витрати вимкнено."))
        if parts and parts[0] not in PERIODS:
            raise ValueError("Формат: /costs [week|month] · /costs weekly on|off")
        key = parts[0] if parts else "week"
        keyboard = [[("• " + n if k == key else n, f"cmd:costs {k}") for k, n in (("week", "Тиждень"), ("month", "30 днів"))]]
        return Reply(self.costs_report(key), keyboard)
