"""User preferences: initial values from profile.toml, runtime edits via the bot (stored in SQLite)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, time
from pathlib import Path

from .models import Severity

LANGUAGES = ("uk", "en")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_hhmm(value: str) -> time:
    match = _TIME_RE.match(value.strip())
    if not match:
        raise ValueError(f"bad time: {value!r}, expected HH:MM")
    return time(int(match.group(1)), int(match.group(2)))


DEFAULT_URGENT_ASSETS = ("BTC", "ETH", "NVDA")
ASSET_SPEC = re.compile(r"[A-Z0-9.\-]{1,12}(:(crypto|stock))?")


@dataclass
class Preferences:
    urgent_threshold: int = 80
    important_threshold: int = 55
    min_severity: str = "important"  # lowest severity that is pushed: important | urgent
    topics_disabled: list[str] = field(default_factory=list)
    sources_disabled: list[str] = field(default_factory=list)
    quiet_enabled: bool = True
    quiet_start: str = "23:00"
    quiet_end: str = "07:30"
    urgent_in_quiet: str = "sound"  # sound | silent | hold
    lang: str = "uk"
    paused: bool = False
    ai_enabled: bool = True
    assets: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    notes: str = ""  # free-form context for the AI ("salary in UAH, savings in USD...")
    # News about your own holdings: separate thresholds, lowest pushed level and quiet hours.
    portfolio_urgent_threshold: int = 75
    portfolio_important_threshold: int = 40
    portfolio_min_severity: str = "important"
    portfolio_quiet_enabled: bool = True
    portfolio_quiet_start: str = "22:00"
    portfolio_quiet_end: str = "08:00"
    translate_lang: str = "uk"  # language of the «Переклад» button in /news
    # Monthly reminder to send the broker statement (broker/reminders.py).
    report_reminder_enabled: bool = True
    report_reminder_day: int = 6
    report_reminder_repeat_day: int = 10
    report_reminder_time: str = "10:00"
    report_reminder_max: int = 3
    # Urgent pushes (docs/URGENT_STUDY.md): only events of the kinds that sharply moved the watched assets.
    # No daily cap or interval: in a crisis every new event arrives; only the same event is merged.
    urgent_enabled: bool = True
    urgent_assets: list[str] = field(default_factory=lambda: list(DEFAULT_URGENT_ASSETS))  # "BTC", "SOL:crypto"
    urgent_event_threshold: int = 75  # filter score (rules + similarity) for an urgent candidate
    urgent_ai_verify: bool = True  # the model confirms candidates (when AI is on and a key is set)
    urgent_merge_hours: int = 6  # a related item within this time is appended to the earlier message
    # Real impact of urgent alerts (market/alert_impact.py, /report): a move of at least this many % within 7 days
    # after the news means the alert mattered. BTC/ETH 5 %, NVDA 7 % (docs/MOVES_STUDY.md); others: 5 % crypto, 7 %.
    impact_thresholds: dict[str, float] = field(default_factory=lambda: {"BTC": 5.0, "ETH": 5.0, "NVDA": 7.0})
    impact_weekly: bool = True  # a short summary once a week
    impact_weekly_day: int = 0  # 0 = Monday
    impact_weekly_time: str = "09:00"
    # Sharp moves of the price itself (market/price_watch.py, /urgent price): crypto from the 4-hour high or low,
    # stocks from the previous close. About 2 alerts a month for BTC at 5 % and 2-3 for ETH at 7 % (2024-2026).
    price_alerts: bool = True
    price_thresholds: dict[str, float] = field(default_factory=lambda: {"BTC": 5.0, "ETH": 7.0, "NVDA": 7.0})
    # Scheduled news digests (/digest): {"time": "08:00", "days": "daily|weekdays|weekly", "level": "i|a",
    # "portfolio": bool, "last": "YYYY-MM-DD"}
    digests: list[dict] = field(default_factory=list)
    # Portfolio news push only for a catastrophe at a large direct holding, with the reason in the message.
    portfolio_push_enabled: bool = True
    portfolio_push_threshold: int = 90
    portfolio_push_min_weight: float = 10.0
    # News messages on/off (/news off): urgent alerts, portfolio pushes, digests. Unlike /pause, service messages
    # (spend report, tax and broker reminders, price targets) still arrive; news are still collected for /news.
    news_enabled: bool = True
    # Weekly AI spend report (/costs): tokens and estimated dollars from data/usage.jsonl.
    cost_weekly: bool = True
    cost_weekly_day: int = 0  # 0 = Monday
    cost_weekly_time: str = "09:00"

    # --- derived helpers -------------------------------------------------

    def severity_for(self, score: int) -> Severity:
        if score >= self.urgent_threshold:
            return Severity.URGENT
        if score >= self.important_threshold:
            return Severity.IMPORTANT
        return Severity.INFO

    @property
    def min_push_severity(self) -> Severity:
        return Severity.parse(self.min_severity)

    def portfolio_severity_for(self, score: int) -> Severity:
        if score >= self.portfolio_urgent_threshold:
            return Severity.URGENT
        if score >= self.portfolio_important_threshold:
            return Severity.IMPORTANT
        return Severity.INFO

    @property
    def portfolio_min_push_severity(self) -> Severity:
        return Severity.parse(self.portfolio_min_severity)

    def topic_enabled(self, topic: str) -> bool:
        return topic not in self.topics_disabled

    def source_enabled(self, source_id: str) -> bool:
        return source_id not in self.sources_disabled

    def in_quiet_hours(self, now: datetime) -> bool:
        return self.quiet_enabled and _within(now, self.quiet_start, self.quiet_end)

    def in_portfolio_quiet_hours(self, now: datetime) -> bool:
        return self.portfolio_quiet_enabled and _within(now, self.portfolio_quiet_start, self.portfolio_quiet_end)

    def profile_text(self) -> str:
        """Stable textual description of the user's situation for the model prompt."""
        lines = []
        if self.assets:
            lines.append("Assets and exposures: " + ", ".join(self.assets))
        if self.regions:
            lines.append("Regions of interest: " + ", ".join(self.regions))
        if self.keywords:
            lines.append("Watch keywords: " + ", ".join(self.keywords))
        if self.notes:
            lines.append("Notes: " + self.notes)
        return "\n".join(lines) or "No specific profile provided."

    # --- validation & serialization ---------------------------------------

    def validate(self) -> None:
        if not 0 <= self.important_threshold <= 100 or not 0 <= self.urgent_threshold <= 100:
            raise ValueError("thresholds must be within 0..100")
        if self.important_threshold > self.urgent_threshold:
            raise ValueError("important threshold must not exceed urgent threshold")
        if self.min_severity not in ("important", "urgent"):
            raise ValueError("min_severity must be important or urgent")
        if self.urgent_in_quiet not in ("sound", "silent", "hold"):
            raise ValueError("urgent_in_quiet must be sound, silent or hold")
        if self.lang not in LANGUAGES:
            raise ValueError(f"lang must be one of {LANGUAGES}")
        parse_hhmm(self.quiet_start)
        parse_hhmm(self.quiet_end)
        if not 0 <= self.portfolio_important_threshold <= self.portfolio_urgent_threshold <= 100:
            raise ValueError("portfolio thresholds must be within 0..100, important not above urgent")
        if self.portfolio_min_severity not in ("important", "urgent"):
            raise ValueError("portfolio_min_severity must be important or urgent")
        parse_hhmm(self.portfolio_quiet_start)
        parse_hhmm(self.portfolio_quiet_end)
        if not 1 <= self.report_reminder_day <= self.report_reminder_repeat_day <= 28:
            raise ValueError("reminder days must be 1..28, the repeat not before the first")
        if self.translate_lang not in ("uk", "en", "cs", "ru", "de", "pl"):
            raise ValueError("translate_lang must be uk, en, cs, ru, de or pl")
        if not 1 <= self.report_reminder_max <= 6:
            raise ValueError("report_reminder_max must be 1..6")
        parse_hhmm(self.report_reminder_time)
        if not 0 <= self.urgent_event_threshold <= 100 or not 0 <= self.portfolio_push_threshold <= 100:
            raise ValueError("urgent and portfolio push thresholds must be within 0..100")
        if not 0 <= self.urgent_merge_hours <= 48:
            raise ValueError("urgent_merge_hours must be 0..48")
        if not 0 <= self.portfolio_push_min_weight <= 100:
            raise ValueError("portfolio_push_min_weight must be 0..100")
        if not 0 <= self.cost_weekly_day <= 6:
            raise ValueError("cost_weekly_day must be 0..6 (0 = Monday)")
        parse_hhmm(self.cost_weekly_time)
        if not all(isinstance(v, (int, float)) and 1 <= v <= 50 for v in self.price_thresholds.values()):
            raise ValueError("price_thresholds must be within 1..50 %")
        if not all(isinstance(c, str) and ASSET_SPEC.fullmatch(c) for c in self.urgent_assets):
            raise ValueError("urgent_assets must be tickers like BTC, NVDA or SOL:crypto")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Preferences":
        known = {f.name for f in fields(cls)}
        data = dict(data)
        # Settings saved by the previous version (crypto-only filter with daily limits).
        if "urgent_assets" not in data and "crypto_coins" in data:
            data["urgent_assets"] = list(dict.fromkeys([*data["crypto_coins"], *DEFAULT_URGENT_ASSETS]))
        if "urgent_enabled" not in data and "crypto_enabled" in data:
            data["urgent_enabled"] = data["crypto_enabled"]
        prefs = cls(**{k: v for k, v in data.items() if k in known})
        prefs.validate()
        return prefs

    @classmethod
    def from_profile_file(cls, path: Path) -> "Preferences":
        """Read profile.toml (falls back to defaults when the file is missing)."""
        if not path.is_file():
            return cls()
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
        data: dict = {}
        data.update(raw.get("alerts", {}))
        quiet = raw.get("quiet_hours", {})
        if quiet:
            data["quiet_enabled"] = quiet.get("enabled", True)
            data["quiet_start"] = quiet.get("start", "23:00")
            data["quiet_end"] = quiet.get("end", "07:30")
            data["urgent_in_quiet"] = quiet.get("urgent", "sound")
        profile = raw.get("profile", {})
        for key in ("assets", "keywords", "regions", "notes"):
            if key in profile:
                data[key] = profile[key]
        pa = raw.get("portfolio_alerts", {})
        for key, field_name in (
            ("urgent_threshold", "portfolio_urgent_threshold"),
            ("important_threshold", "portfolio_important_threshold"),
            ("min_severity", "portfolio_min_severity"),
            ("quiet_enabled", "portfolio_quiet_enabled"),
            ("quiet_start", "portfolio_quiet_start"),
            ("quiet_end", "portfolio_quiet_end"),
        ):
            if key in pa:
                data[field_name] = pa[key]
        rr = raw.get("report_reminders", {})
        for key in ("enabled", "day", "repeat_day", "time", "max"):
            if key in rr:
                data[f"report_reminder_{key}"] = rr[key]
        urgent = raw.get("urgent", {})
        for key, field_name in (
            ("enabled", "urgent_enabled"),
            ("assets", "urgent_assets"),
            ("threshold", "urgent_event_threshold"),
            ("ai_verify", "urgent_ai_verify"),
            ("merge_hours", "urgent_merge_hours"),
        ):
            if key in urgent:
                data[field_name] = urgent[key]
        for key, field_name in (
            ("push_enabled", "portfolio_push_enabled"),
            ("push_threshold", "portfolio_push_threshold"),
            ("push_min_weight", "portfolio_push_min_weight"),
        ):
            if key in pa:
                data[field_name] = pa[key]
        if "translate_lang" in raw:
            data["translate_lang"] = raw["translate_lang"]
        if "lang" in raw:
            data["lang"] = raw["lang"]
        if "topics_disabled" in raw:
            data["topics_disabled"] = raw["topics_disabled"]
        if "sources_disabled" in raw:
            data["sources_disabled"] = raw["sources_disabled"]
        return cls.from_dict(data)


def _within(now: datetime, start_s: str, end_s: str) -> bool:
    start, end, current = parse_hhmm(start_s), parse_hhmm(end_s), now.time()
    if start == end:
        return False
    if start < end:
        return start <= current < end
    return current >= start or current < end
