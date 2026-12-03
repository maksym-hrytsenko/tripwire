"""/report: what the urgent alerts really did to prices (market/alert_impact.py), the base for tuning the criteria."""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from . import texts

if TYPE_CHECKING:
    from .handlers import Reply

PERIODS = {"week": (7, "за тиждень"), "month": (30, "за місяць"), "all": (None, "за весь час")}
WINDOW_NAMES = {"1h": "1г", "4h": "4г", "24h": "24г", "3d": "3д", "7d": "7д"}
REACTION = {"instant": "миттєво", "drift": "дрейф за дні", "none": "без руху", "pending": "ще міряється"}
OUTCOME = {"held": "утримався", "reverted": "відкотився", "full": "повернувся до рівня до новини", "": ""}


def _pct(v: float) -> str:
    return ("+" if v > 0 else "−" if v < 0 else "") + f"{abs(v):.1f}%"


def report_text(summary: dict, rows: list[dict], period: str, thresholds: dict[str, float], *, tz: str,
                limit: int = 8) -> str:
    lines = [f"<b>📊 Реальний вплив термінових</b> ({period})"]
    n = summary["alerts"]
    if not n:
        lines.append("Термінових сповіщень про ринок за цей час не було.")
    else:
        done = summary["affected"] + summary["drift"] + summary["not"]
        share = f" ({summary['affected'] * 100 // done} % з виміряних)" if done else ""
        lines.append(f"Сповіщень: {n} · ✅ рух від порогу за добу: {summary['affected']}{share} · "
                     f"〰️ лише за дні: {summary['drift']} · ➖ без руху: {summary['not']} · ⏳ міряється: "
                     f"{summary['pending']}"
                     + (f" · немає цін: {summary['no_data']}" if summary.get("no_data") else ""))
    lines.append("Пороги: " + ", ".join(f"{a} {v:g} %" for a, v in thresholds.items())
                 + " (/report threshold BTC 5)")
    if summary["by_type"]:
        lines.append("\n<b>За типами подій</b> (✅ за добу / 〰️ за дні / ➖ ні / ⏳, медіана найбільшого руху)")
        for label, t in sorted(summary["by_type"].items(), key=lambda kv: -kv[1]["alerts"]):
            lines.append(f"• {html.escape(label)}: {t['affected']} / {t['drift']} / {t['not']} / {t['pending']}, "
                         f"{t['median_move']:.1f} %")
    items: dict[str, list[dict]] = {}
    for r in rows:
        items.setdefault(r["item_id"], []).append(r)
    if items:
        lines.append("\n<b>Останні</b>")
        zone = ZoneInfo(tz)
        for item_rows in list(items.values())[:limit]:
            first = item_rows[0]
            when = datetime.fromisoformat(first["sent_at"]).astimezone(zone).strftime("%d.%m %H:%M")
            lines.append(f"• {when} «{html.escape(first['title'][:120])}»")
            for r in item_rows:
                changes = " · ".join(f"{WINDOW_NAMES[w]} {_pct(v)}" for w, v in r["changes"].items())
                if r["verdict"] == "affected":
                    verdict = "✅ вплинула"
                elif r["verdict"] == "drift":
                    verdict = "〰️ рух лише за дні"
                elif r["verdict"] == "not":
                    verdict = "➖ не вплинула"
                elif r["verdict"] == "no_data":
                    verdict = "немає цін"
                else:
                    verdict = "⏳ ще міряється"
                extra = ", ".join(x for x in (REACTION.get(r["reaction"], ""), OUTCOME.get(r["outcome"], "")) if x)
                lines.append(f"   {html.escape(r['asset'])} (поріг {r['threshold']:g} %): {changes or 'ще немає вимірів'}"
                             f" → {verdict}{', ' + extra if extra and r['verdict'] != 'pending' else ''}")
    lines.append("\n" + texts.REPORT_FOOTER)
    return "\n".join(lines)


class ReportCommands:
    def cmd_report(self, args: str) -> "Reply":
        from .handlers import Reply

        if getattr(self, "impact", None) is None:
            return Reply(texts.IMPACT_OFF)
        parts = args.lower().split()
        if parts and parts[0] in ("threshold", "поріг"):
            if len(parts) != 3:
                raise ValueError("Формат: /report threshold BTC 5 (відсотки руху від ціни на момент новини)")
            asset = parts[1].upper()
            if not re.fullmatch(r"[A-Z0-9.]{1,10}", asset):
                raise ValueError("актив — тикер латиницею, напр. BTC, ETH, NVDA")
            try:
                value = float(parts[2].replace(",", "."))
            except ValueError:
                raise ValueError("поріг — число відсотків, напр. 5") from None
            if not 0.5 <= value <= 50:
                raise ValueError("поріг має бути від 0,5 до 50 %")
            self.prefs.update(lambda p: p.impact_thresholds.__setitem__(asset, value))
            return Reply(f"{texts.SAVED} Поріг значущого руху {html.escape(asset)}: {value:g} %. "
                         "Діє для нових сповіщень.")
        if parts and parts[0] in ("weekly", "щотижня"):
            if len(parts) < 2 or parts[1] not in ("on", "off"):
                raise ValueError("Формат: /report weekly on|off")
            self.prefs.update(lambda p: setattr(p, "impact_weekly", parts[1] == "on"))
            p = self.prefs.current
            days = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]
            return Reply(texts.SAVED + (f" Зведення щотижня в {days[p.impact_weekly_day]} о {p.impact_weekly_time}."
                                        if p.impact_weekly else " Щотижневе зведення вимкнено."))
        key = parts[0] if parts and parts[0] in PERIODS else "month"
        days, label = PERIODS[key]
        since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
        text = report_text(self.impact.summary(since), self.impact.rows(since), label,
                           self.prefs.current.impact_thresholds, tz=self.tz)
        keyboard = [[("• " + n if k == key else n, f"rep:{k}") for k, n in
                     (("week", "Тиждень"), ("month", "Місяць"), ("all", "Усе"))]]
        if getattr(self, "analytics_url", None):
            keyboard.append([("📈 Звіт на сторінці", "webapp:" + self.analytics_url + "#impact")])
        return Reply(text[:4000], keyboard)
