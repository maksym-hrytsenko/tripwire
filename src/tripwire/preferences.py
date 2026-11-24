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

    def topic_enabled(self, topic: str) -> bool:
        return topic not in self.topics_disabled

    def source_enabled(self, source_id: str) -> bool:
        return source_id not in self.sources_disabled

    def in_quiet_hours(self, now: datetime) -> bool:
        if not self.quiet_enabled:
            return False
        start, end, current = parse_hhmm(self.quiet_start), parse_hhmm(self.quiet_end), now.time()
        if start == end:
            return False
        if start < end:
            return start <= current < end
        return current >= start or current < end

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

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Preferences":
        known = {f.name for f in fields(cls)}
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
        if "lang" in raw:
            data["lang"] = raw["lang"]
        if "topics_disabled" in raw:
            data["topics_disabled"] = raw["topics_disabled"]
        if "sources_disabled" in raw:
            data["sources_disabled"] = raw["sources_disabled"]
        return cls.from_dict(data)
