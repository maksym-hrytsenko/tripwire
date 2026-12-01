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
        "history": "📈 <b>Раніше</b>: схожі події ({n}) рухали {asset} в середньому на {move} за {window}; "
        "помітний вплив у {k} з {n}. Це статистика минулого, не прогноз.",
        "windows": {"m": "{n} хв", "h": "{n} год", "d": "{n} дн."},
        "portfolio": "Ваш портфель",
        "direct": "пряма позиція",
        "of_portfolio": "портфеля",
        "via": "у {fund}: {w:.1f}% фонду",
        "approx": "≈ {s:.2f}% вашого портфеля",
        "total": "разом ≈ {s:.2f}%",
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
        "history": "📈 <b>Before</b>: similar events ({n}) moved {asset} by {move} on average within {window}; "
        "a notable impact in {k} of {n}. Past statistics, not a forecast.",
        "windows": {"m": "{n} min", "h": "{n} h", "d": "{n} d"},
        "portfolio": "Your portfolio",
        "direct": "direct holding",
        "of_portfolio": "of the portfolio",
        "via": "in {fund}: {w:.1f}% of the fund",
        "approx": "≈ {s:.2f}% of your portfolio",
        "total": "total ≈ {s:.2f}%",
    },
}

MAX_MESSAGE = 4000  # Telegram limit is 4096 characters


def esc(value: str) -> str:
    return html.escape(value, quote=False)


def format_time(dt: datetime, tz: str) -> str:
    local = dt.astimezone(ZoneInfo(tz))
    return local.strftime("%d.%m %H:%M")


_ARROWS = {"up": "↑", "down": "↓", "unclear": "↕"}
_IMPACT = {"uk": {"high": "сильний", "medium": "помірний", "low": "слабкий"},
           "en": {"high": "strong", "medium": "moderate", "low": "weak"}}


def direction_line(direction: dict[str, str], impact: str, lang: str = "uk") -> str:
    """The model's view of the likely effect: "🧭 Можливий вплив: сильний · BTC ↓ · NVDA ↕"."""
    words = _IMPACT.get(lang, _IMPACT["uk"])
    pieces = [words.get(impact, "")] if impact else []
    pieces += [f"{esc(a)} {_ARROWS.get(d, '↕')}" for a, d in direction.items()]
    title = "Можливий вплив (оцінка ШІ, не прогноз)" if lang == "uk" else "Possible effect (AI estimate, not a forecast)"
    return f"🧭 {title}: " + " · ".join(p for p in pieces if p)


def format_alert(alert: Alert, rules: RuleBook, *, lang: str = "uk", tz: str = "Europe/Kyiv") -> str:
    labels = LABELS.get(lang, LABELS["uk"])
    topic_labels = [rules.label(t, lang) for t in alert.topics[:2]]
    header = labels[alert.severity]
    if topic_labels:
        header += " · " + " / ".join(topic_labels)
    if alert.label:
        header += " · ⚡ " + alert.label
    if alert.assets:
        header += " · " + ", ".join(alert.assets)

    parts = [esc(header), f"<b>{esc(alert.headline)}</b>"]
    if alert.summary:
        parts.append(esc(alert.summary))
    if alert.direction or alert.impact:
        parts.append(direction_line(alert.direction, alert.impact, lang))
    if alert.why:
        parts.append(f"🎯 {esc(alert.why)}")

    impact_lines = []
    for key in ("markets", "currencies", "sectors", "assets"):
        values = getattr(alert.affects, key)
        if values:
            impact_lines.append(f"{labels[key]}: {esc(', '.join(values[:6]))}")
    if impact_lines:
        parts.append(f"📊 <b>{labels['impact']}</b>: " + "; ".join(impact_lines))
    if alert.profile_impact:
        parts.append(f"💼 <b>{labels['for_you']}</b>: {esc(alert.profile_impact)}")
    if alert.portfolio is not None:
        parts.append(format_portfolio(alert.portfolio, labels, lang))
    if alert.history is not None:
        parts.append(format_history(alert.history, labels))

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


def format_portfolio(match, labels: dict, lang: str) -> str:
    """One entry per company: direct holding and/or the funds it sits in, plus the total share."""
    by_ticker: dict[str, list] = {}
    for e in match.exposures:
        by_ticker.setdefault(e.ticker, []).append(e)
    pieces = []
    for ticker, exposures in list(by_ticker.items())[:4]:
        details = []
        for e in sorted(exposures, key=lambda e: bool(e.via)):
            if e.via:
                detail = labels["via"].format(fund=esc(e.via), w=e.fund_weight or 0.0)
                if e.portfolio_share is not None:
                    detail += ", " + labels["approx"].format(s=e.portfolio_share)
            else:
                detail = labels["direct"]
                if e.portfolio_share is not None:
                    detail += f" {e.portfolio_share:g}% {labels['of_portfolio']}"
            details.append(detail)
        shares = [e.portfolio_share for e in exposures if e.portfolio_share is not None]
        if len(exposures) > 1 and len(shares) == len(exposures):
            details.append(labels["total"].format(s=sum(shares)))
        pieces.append(f"{esc(ticker)} ({'; '.join(details)})")
    return f"💼 <b>{labels['portfolio']}</b> · {esc(match.kind.label(lang))}: " + " · ".join(pieces)


def window_label(window: str, labels: dict) -> str:
    return labels["windows"][window[-1]].format(n=window[:-1])


def format_history(hint, labels: dict) -> str:
    return labels["history"].format(
        n=hint.events, asset=esc(hint.asset_label), move=hint.move_text(), window=window_label(hint.window, labels),
        k=hint.impactful,
    )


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
