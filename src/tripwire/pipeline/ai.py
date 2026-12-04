"""Optional model-based assessment: importance, Ukrainian (or English) summary and market impact.

Only items that survive rules and deduplication reach this stage, every response is cached,
and a daily budget caps spending.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from typing import Any

import anthropic

from ..models import AiResult, Affects, NewsItem, RuleResult
from ..preferences import Preferences
from ..monitoring import usage as usage_log
from ..storage.db import Database

log = logging.getLogger(__name__)

LANGUAGE_NAMES = {"uk": "Ukrainian", "en": "English"}

# USD per million tokens: (input, output, cache read). Source: Anthropic pricing, November 2026.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
CACHE_WRITE_MULTIPLIER = 1.25

# Models that accept the server-side refusal fallback (Haiku has none).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SEVERITIES = ["urgent", "important", "info", "ignore"]


def output_schema(topic_ids: list[str]) -> dict[str, Any]:
    string_list = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {
            "importance": {"type": "integer"},
            "severity": {"type": "string", "enum": SEVERITIES},
            "headline": {"type": "string"},
            "summary": {"type": "string"},
            "topics": {"type": "array", "items": {"type": "string", "enum": topic_ids}},
            "affects": {
                "type": "object",
                "properties": {
                    "markets": string_list,
                    "currencies": string_list,
                    "sectors": string_list,
                    "assets": string_list,
                },
                "required": ["markets", "currencies", "sectors", "assets"],
                "additionalProperties": False,
            },
            "profile_impact": {"type": "string"},
        },
        "required": ["importance", "severity", "headline", "summary", "topics", "affects", "profile_impact"],
        "additionalProperties": False,
    }


def headline_schema() -> dict[str, Any]:
    """Compact output for headline-only triage: fewer output tokens than the full schema."""
    short_list = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "object",
        "properties": {
            "importance": {"type": "integer"},
            "severity": {"type": "string", "enum": SEVERITIES},
            "headline": {"type": "string"},
            "markets": short_list,
            "currencies": short_list,
        },
        "required": ["importance", "severity", "headline", "markets", "currencies"],
        "additionalProperties": False,
    }


def verify_schema(assets: list[str]) -> dict[str, Any]:
    """Level 3 of the urgent filter: confirm the event, its impact and direction, and a short version."""
    return {
        "type": "object",
        "properties": {
            "urgent": {"type": "boolean"},
            "impact": {"type": "string", "enum": ["high", "medium", "low"]},
            "direction": {
                "type": "object",
                "properties": {a: {"type": "string", "enum": ["up", "down", "unclear"]} for a in assets},
                "required": list(assets),
                "additionalProperties": False,
            },
            "summary": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["urgent", "impact", "direction", "summary", "reason"],
        "additionalProperties": False,
    }


VERIFY_EXCERPT_CHARS = 300  # the model sees the headline and this much of the text, never the whole article


def build_verify_message(item: NewsItem) -> str:
    excerpt = " ".join(item.summary.split())
    if excerpt.lower().startswith(item.title.lower()):
        excerpt = excerpt[len(item.title):].strip(" .:-—")
    if len(excerpt) > VERIFY_EXCERPT_CHARS:
        excerpt = excerpt[: VERIFY_EXCERPT_CHARS - 1].rstrip() + "…"
    lines = [f"Source: {item.source_name}{' (official)' if item.official else ''}", f"Headline: {item.title}"]
    if excerpt:
        lines.append(f"Excerpt: {excerpt}")
    return "\n".join(lines)


@dataclass
class UrgentCheck:
    urgent: bool
    impact: str
    direction: dict[str, str]
    summary: str
    reason: str
    cached: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any], cached: bool = False) -> "UrgentCheck":
        impact = data.get("impact", "low")
        direction = {str(k): (v if v in ("up", "down") else "unclear") for k, v in (data.get("direction") or {}).items()}
        return cls(bool(data.get("urgent", False)), impact if impact in ("high", "medium", "low") else "low",
                   direction, str(data.get("summary", "")).strip(), str(data.get("reason", "")).strip(), cached)


def build_system_prompt(prefs: Preferences, topic_ids: list[str], headline_only: bool = False) -> str:
    name = "assess_headline.md" if headline_only else "assess.md"
    template = resources.files("tripwire.prompts").joinpath(name).read_text(encoding="utf-8")
    return (
        template.replace("{language}", LANGUAGE_NAMES.get(prefs.lang, "Ukrainian"))
        .replace("{topics}", ", ".join(topic_ids))
        .replace("{profile}", prefs.profile_text())
    )


def build_headline_message(item: NewsItem) -> str:
    return f"{item.source_name}{' (official)' if item.official else ''}: {item.title}"


def build_user_message(item: NewsItem, rules: RuleResult, cluster_sources: int) -> str:
    lines = [
        f"Source: {item.source_name}{' (official)' if item.official else ''}",
        f"Published (UTC): {item.published_at.astimezone(timezone.utc):%Y-%m-%d %H:%M}",
        f"URL: {item.url}",
        f"Title: {item.title}",
    ]
    if item.summary:
        lines.append(f"Text: {item.summary}")
    lines.append(f"Rule-based pre-score: {rules.score} (topics: {', '.join(rules.topics) or 'none'})")
    if cluster_sources > 1:
        lines.append(f"Reported by {cluster_sources} sources so far.")
    return "\n".join(lines)


def estimate_cost(model: str, usage: Any) -> float:
    price_in, price_out, price_cache = PRICES.get(model, PRICES["claude-opus-5-5"])
    tokens_in = getattr(usage, "input_tokens", 0) or 0
    tokens_out = getattr(usage, "output_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (
        tokens_in * price_in
        + tokens_out * price_out
        + cache_read * price_cache
        + cache_write * price_in * CACHE_WRITE_MULTIPLIER
    ) / 1_000_000


def parse_response(response: Any) -> dict[str, Any] | None:
    if getattr(response, "stop_reason", None) == "refusal":
        return None
    for block in response.content:
        if getattr(block, "type", None) == "text":
            try:
                data = json.loads(block.text)
            except json.JSONDecodeError:
                return None
            return data if isinstance(data, dict) else None
    return None


def result_from_dict(data: dict[str, Any], cost: float = 0.0, cached: bool = False) -> AiResult:
    if "affects" not in data and ("markets" in data or "currencies" in data):  # headline schema
        data = {**data, "affects": {"markets": data.get("markets", [])[:3], "currencies": data.get("currencies", [])[:3]}}
    importance = int(data.get("importance", 0))
    severity = data.get("severity", "info")
    return AiResult(
        importance=max(0, min(100, importance)),
        severity=severity if severity in SEVERITIES else "info",
        headline=str(data.get("headline", "")).strip(),
        summary=str(data.get("summary", "")).strip(),
        topics=[str(t) for t in data.get("topics", [])],
        affects=Affects.from_dict(data.get("affects")),
        profile_impact=str(data.get("profile_impact", "")).strip(),
        cost_usd=cost,
        cached=cached,
    )


@dataclass
class AiStats:
    calls: int = 0
    cache_hits: int = 0
    errors: int = 0
    skipped_budget: int = 0


class AiAssessor:
    def __init__(
        self,
        client: Any,
        db: Database,
        *,
        model: str,
        effort: str,
        daily_budget_usd: float,
        topic_ids: list[str],
        max_tokens: int | None = None,
        headline_only: bool = False,
    ):
        self._client = client
        self._db = db
        self.model = model
        self.effort = effort
        self.daily_budget_usd = daily_budget_usd
        self.topic_ids = topic_ids
        self.headline_only = headline_only
        # Headline answers are a few dozen tokens; the cap leaves room for brief thinking.
        self.max_tokens = max_tokens or (1024 if headline_only else 2048)
        self.stats = AiStats()

    @classmethod
    def create(cls, api_key: str, db: Database, **kwargs: Any) -> "AiAssessor":
        client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=2, timeout=60.0)
        return cls(client, db, **kwargs)

    def cache_key(self, item: NewsItem, prefs: Preferences) -> str:
        mode = "headline" if self.headline_only else "full"
        text = "" if self.headline_only else item.summary
        basis = "\x1f".join([self.model, mode, prefs.lang, prefs.profile_text(), item.title, text])
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()

    def build_request(self, item: NewsItem, rules: RuleResult, prefs: Preferences, cluster_sources: int) -> dict[str, Any]:
        """The exact keyword arguments sent to the Messages API (kept separate for tests)."""
        if self.headline_only:
            # The short prompt is below the minimum cacheable length, so no cache_control.
            return self._with_fallback({
                "model": self.model,
                "max_tokens": self.max_tokens,
                "system": build_system_prompt(prefs, self.topic_ids, headline_only=True),
                "messages": [{"role": "user", "content": build_headline_message(item)}],
                "output_config": {
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": headline_schema()},
                },
            })
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            # Stable prefix (instructions + profile) first so prompt caching can reuse it.
            "system": [
                {
                    "type": "text",
                    "text": build_system_prompt(prefs, self.topic_ids),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": build_user_message(item, rules, cluster_sources)}],
            "output_config": {
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": output_schema(self.topic_ids)},
            },
        }
        return self._with_fallback(request)

    def _with_fallback(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.model in FALLBACK_MODELS:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        return request

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def budget_left(self) -> float:
        return self.daily_budget_usd - self._db.ai_spend_today(self._today())

    def build_verify_request(self, item: NewsItem, event_label: str, assets: list[str], prefs: Preferences) -> dict[str, Any]:
        template = resources.files("tripwire.prompts").joinpath("verify_urgent.md").read_text(encoding="utf-8")
        system = (template.replace("{assets}", ", ".join(assets)).replace("{event_type}", event_label)
                  .replace("{language}", LANGUAGE_NAMES.get(prefs.lang, "Ukrainian")))
        return self._with_fallback({
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": build_verify_message(item)}],
            "output_config": {"effort": self.effort, "format": {"type": "json_schema", "schema": verify_schema(assets)}},
        })

    async def verify_urgent(self, item: NewsItem, event_label: str, assets: list[str],
                            prefs: Preferences) -> UrgentCheck | None:
        """Level 3: the model confirms an urgent candidate (cached, within the daily budget); None if unavailable."""
        basis = "\x1f".join(["verify", self.model, prefs.lang, event_label, ",".join(assets), build_verify_message(item)])
        key = hashlib.sha256(basis.encode("utf-8")).hexdigest()
        cached = self._db.ai_cache_get(key)
        if cached is not None:
            self.stats.cache_hits += 1
            return UrgentCheck.from_dict(cached, cached=True)
        data = await self._call(item, self.build_verify_request(item, event_label, assets, prefs))
        if data is None:
            return None
        self._db.ai_cache_put(key, data)
        return UrgentCheck.from_dict(data)

    async def _call(self, item: NewsItem, request: dict[str, Any]) -> dict[str, Any] | None:
        if self.budget_left() <= 0:
            self.stats.skipped_budget += 1
            log.warning("ai daily budget exhausted, using rules only", extra={"item": item.id})
            return None
        try:
            if "betas" in request:
                response = await self._client.beta.messages.create(**request)
            else:
                response = await self._client.messages.create(**request)
        except anthropic.RateLimitError:
            self.stats.errors += 1
            log.warning("ai rate limited", extra={"item": item.id})
            return None
        except anthropic.APIStatusError as exc:
            self.stats.errors += 1
            log.error("ai api error", extra={"status": exc.status_code, "item": item.id})
            return None
        except anthropic.APIConnectionError:
            self.stats.errors += 1
            log.error("ai connection error", extra={"item": item.id})
            return None
        cost = estimate_cost(self.model, response.usage)
        self._db.ai_spend_add(self._today(), cost)
        usage_log.record("verify_urgent", model=self.model, usage=response.usage, cost_usd=cost)
        self.stats.calls += 1
        data = parse_response(response)
        if data is None:
            self.stats.errors += 1
            log.warning("ai returned no usable result", extra={"item": item.id, "stop": response.stop_reason})
        return data

    async def assess(
        self, item: NewsItem, rules: RuleResult, prefs: Preferences, cluster_sources: int = 1
    ) -> AiResult | None:
        key = self.cache_key(item, prefs)
        cached = self._db.ai_cache_get(key)
        if cached is not None:
            self.stats.cache_hits += 1
            return result_from_dict(cached, cached=True)

        if self.budget_left() <= 0:
            self.stats.skipped_budget += 1
            log.warning("ai daily budget exhausted, using rules only", extra={"item": item.id})
            return None

        request = self.build_request(item, rules, prefs, cluster_sources)
        try:
            if "betas" in request:
                response = await self._client.beta.messages.create(**request)
            else:
                response = await self._client.messages.create(**request)
        except anthropic.RateLimitError:
            self.stats.errors += 1
            log.warning("ai rate limited", extra={"item": item.id})
            return None
        except anthropic.APIStatusError as exc:
            self.stats.errors += 1
            log.error("ai api error", extra={"status": exc.status_code, "item": item.id})
            return None
        except anthropic.APIConnectionError:
            self.stats.errors += 1
            log.error("ai connection error", extra={"item": item.id})
            return None

        cost = estimate_cost(self.model, response.usage)
        self._db.ai_spend_add(self._today(), cost)
        usage_log.record("assess_headline" if self.headline_only else "assess", model=self.model,
                         usage=response.usage, cost_usd=cost)
        self.stats.calls += 1
        data = parse_response(response)
        if data is None:
            self.stats.errors += 1
            log.warning("ai returned no usable result", extra={"item": item.id, "stop": response.stop_reason})
            return None
        self._db.ai_cache_put(key, data)
        return result_from_dict(data, cost=cost)
