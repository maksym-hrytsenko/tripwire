"""Cheap rule-based importance scoring (keywords, modifiers, source weight, user profile)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from ..models import Affects, NewsItem, RuleResult
from ..preferences import Preferences

LEVELS = ("critical", "strong", "medium", "weak")


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w]){pattern}(?![\w])", re.IGNORECASE)


@dataclass
class Topic:
    id: str
    label_uk: str
    label_en: str
    patterns: dict[str, list[tuple[str, re.Pattern[str]]]]
    affects: Affects

    def label(self, lang: str) -> str:
        return self.label_en if lang == "en" else self.label_uk


@dataclass
class Modifier:
    name: str
    score: int
    patterns: list[re.Pattern[str]]


@dataclass
class RuleBook:
    scoring: dict[str, float]
    topics: dict[str, Topic]
    modifiers: list[Modifier] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None = None) -> "RuleBook":
        if path is None:
            raw_text = resources.files("tripwire.data").joinpath("rules.toml").read_text(encoding="utf-8")
            data = tomllib.loads(raw_text)
        else:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RuleBook":
        topics = {}
        for topic_id, spec in data.get("topics", {}).items():
            patterns = {
                level: [(p, _compile(p)) for p in spec.get(level, [])] for level in LEVELS
            }
            topics[topic_id] = Topic(
                id=topic_id,
                label_uk=spec.get("label_uk", topic_id),
                label_en=spec.get("label_en", topic_id),
                patterns=patterns,
                affects=Affects.from_dict(spec.get("affects")),
            )
        modifiers = [
            Modifier(name, int(spec["score"]), [_compile(p) for p in spec.get("patterns", [])])
            for name, spec in data.get("modifiers", {}).items()
        ]
        return cls(scoring=dict(data.get("scoring", {})), topics=topics, modifiers=modifiers)

    def label(self, topic_id: str, lang: str) -> str:
        topic = self.topics.get(topic_id)
        return topic.label(lang) if topic else topic_id


def _profile_terms(prefs: Preferences) -> list[str]:
    return [t for t in dict.fromkeys([*prefs.assets, *prefs.keywords, *prefs.regions]) if t.strip()]


class RuleScorer:
    def __init__(self, rules: RuleBook):
        self.rules = rules
        self._profile_cache: tuple[tuple[str, ...], list[tuple[str, re.Pattern[str]]]] = ((), [])

    def _profile_patterns(self, prefs: Preferences) -> list[tuple[str, re.Pattern[str]]]:
        terms = tuple(_profile_terms(prefs))
        if self._profile_cache[0] != terms:
            self._profile_cache = (terms, [(t, _compile(re.escape(t))) for t in terms])
        return self._profile_cache[1]

    def score(self, item: NewsItem, prefs: Preferences, *, extra_sources: int = 0) -> RuleResult:
        s = self.rules.scoring
        text = item.text
        topic_scores: list[tuple[int, str, int]] = []  # (level score, topic id, distinct matches)
        matched: list[str] = []
        reasons: list[str] = []

        for topic in self.rules.topics.values():
            best_level = 0
            hits = 0
            for level in LEVELS:
                for raw, pattern in topic.patterns[level]:
                    if pattern.search(text):
                        hits += 1
                        matched.append(f"{topic.id}:{raw}")
                        best_level = max(best_level, int(s.get(level, 0)))
            if best_level:
                topic_scores.append((best_level, topic.id, hits))

        topic_scores.sort(reverse=True)
        score = 0.0
        topics = [t for _, t, _ in topic_scores]
        affects = Affects()
        if topic_scores:
            level, primary, hits = topic_scores[0]
            extra = min(hits - 1, int(s.get("extra_match_max", 3))) * s.get("extra_match", 5)
            secondary = min(
                sum(lvl for lvl, _, _ in topic_scores[1:]) * s.get("secondary_factor", 0.35),
                s.get("secondary_max", 20),
            )
            score = level + extra + secondary
            reasons.append(f"topic {primary}={level}+{extra:.0f}, secondary +{secondary:.0f}")
            for _, topic_id, _ in topic_scores[:2]:
                affects = affects.merge(self.rules.topics[topic_id].affects)

        for modifier in self.rules.modifiers:
            if any(p.search(text) for p in modifier.patterns):
                score += modifier.score
                reasons.append(f"{modifier.name} {modifier.score:+d}")

        weight_bonus = round((item.weight - 1.0) * s.get("weight_factor", 40))
        if weight_bonus:
            score += weight_bonus
            reasons.append(f"source weight {weight_bonus:+d}")

        profile_hits = [term for term, pattern in self._profile_patterns(prefs) if pattern.search(text)]
        if profile_hits and score > 0:
            bonus = min(len(profile_hits) * s.get("profile_hit", 12), s.get("profile_hit_max", 24))
            score += bonus
            reasons.append(f"profile {profile_hits} +{bonus:.0f}")
            affects = affects.merge(Affects(assets=[t for t in profile_hits if t in prefs.assets]))

        if extra_sources and score > 0:
            bonus = min(extra_sources * s.get("corroboration_per_source", 8), s.get("corroboration_max", 16))
            score += bonus
            reasons.append(f"corroborated by {extra_sources} more source(s) +{bonus:.0f}")

        return RuleResult(
            score=int(max(0, min(100, round(score)))),
            topics=topics,
            matched=matched,
            profile_hits=profile_hits,
            affects=affects,
            reasons=reasons,
        )
