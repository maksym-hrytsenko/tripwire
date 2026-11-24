"""Renders alerts as Telegram HTML messages (uk/en)."""

from __future__ import annotations

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from ..models import Alert, Severity
from ..pipeline.rules import RuleBook

LABELS = {
    "uk": {
        Severity.URGENT: "🔴 ТЕРМІНОВО",
        Severity.IMPORTANT: "🟠 ВАЖЛИВО",
        Severity.INFO: "⚪ ДО ВІДОМА",
        "markets": "ринки",
        "currencies": "валюти",
        "sectors": "сектори",
        "assets": "активи",
        "impact": "Вплив",
        "for_you": "Для вас",
        "more_sources": "ще джерел: {n}",
        "original": "мовою оригіналу",
        "digest_title": "🌙 Поки діяли тихі години ({n}):",
        "score": "оцінка",
    },
    "en": {
        Severity.URGENT: "🔴 URGENT",
        Severity.IMPORTANT: "🟠 IMPORTANT",
        Severity.INFO: "⚪ FYI",
        "markets": "markets",
        "currencies": "currencies",
        "sectors": "sectors",
        "assets": "assets",
        "impact": "Impact",
        "for_you": "For you",
        "more_sources": "{n} more source(s)",
        "original": "original language",
        "digest_title": "🌙 While quiet hours were on ({n}):",
        "score": "score",
    },
}

MAX_MESSAGE = 4000  # Telegram limit is 4096 characters


def esc(value: str) -> str:
    return html.escape(value, quote=False)


def format_time(dt: datetime, tz: str) -> str:
    local = dt.astimezone(ZoneInfo(tz))
    return local.strftime("%d.%m %H:%M")


def format_alert(alert: Alert, rules: RuleBook, *, lang: str = "uk", tz: str = "Europe/Kyiv") -> str:
    labels = LABELS.get(lang, LABELS["uk"])
    topic_labels = [rules.label(t, lang) for t in alert.topics[:2]]
    header = labels[alert.severity]
    if topic_labels:
        header += " · " + " / ".join(topic_labels)

    parts = [esc(header), f"<b>{esc(alert.headline)}</b>"]
    if alert.summary:
        parts.append(esc(alert.summary))

    impact_lines = []
    for key in ("markets", "currencies", "sectors", "assets"):
        values = getattr(alert.affects, key)
        if values:
            impact_lines.append(f"{labels[key]}: {esc(', '.join(values[:6]))}")
    if impact_lines:
        parts.append(f"📊 <b>{labels['impact']}</b>: " + "; ".join(impact_lines))
    if alert.profile_impact:
        parts.append(f"💼 <b>{labels['for_you']}</b>: {esc(alert.profile_impact)}")

    footer = f'🔗 <a href="{html.escape(alert.item.url, quote=True)}">{esc(alert.item.source_name)}</a>'
    footer += f" · 🕒 {format_time(alert.item.published_at, tz)}"
    if alert.extra_sources:
        footer += " · " + labels["more_sources"].format(n=alert.extra_sources)
    footer += f" · {labels['score']} {alert.score}"
    if alert.original_language and lang == "uk":
        footer += f" · {labels['original']}"
    parts.append(footer)

    text = "\n\n".join(parts)
    if len(text) > MAX_MESSAGE:
        text = text[: MAX_MESSAGE - 1] + "…"
    return text


def format_digest(entries: list[dict], *, lang: str = "uk", tz: str = "Europe/Kyiv") -> str:
    """Compact list of alerts held during quiet hours."""
    labels = LABELS.get(lang, LABELS["uk"])
    lines = [esc(labels["digest_title"].format(n=len(entries)))]
    for entry in entries:
        icon = "🔴" if entry.get("severity") == Severity.URGENT.key else "🟠"
        when = format_time(datetime.fromisoformat(entry["published_at"]), tz)
        url = html.escape(entry["url"], quote=True)
        lines.append(f'{icon} {when} <a href="{url}">{esc(entry["headline"])}</a>')
    text = "\n".join(lines)
    return text if len(text) <= MAX_MESSAGE else text[: MAX_MESSAGE - 1] + "…"
