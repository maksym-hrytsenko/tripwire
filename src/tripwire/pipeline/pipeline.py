"""Pipeline: normalize -> dedup -> rules -> (AI) -> severity -> Alert."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Iterable

from ..models import Alert, RawItem, Severity
from ..monitoring.metrics import Metrics
from ..preferences import Preferences
from ..storage.db import Database
from .ai import AiAssessor
from .dedup import Deduplicator, DedupKind
from .normalize import normalize
from .rules import RuleBook, RuleScorer

if TYPE_CHECKING:
    from ..market.feedback import MarketFeedback
    from ..portfolio.matcher import PortfolioMatcher

log = logging.getLogger(__name__)

PUSH_SEVERITY = Severity.URGENT  # general and portfolio news alike
AI_WEIGHT = 0.75  # final score = 0.75 * AI importance + 0.25 * rule score
FALLBACK_SUMMARY_CHARS = 350


@dataclass
class Decision:
    """Why an item was or was not alerted (used by the simulator and logs)."""

    item_id: str
    title: str
    outcome: str  # duplicate | same_event | stale | seed | filtered | below_threshold | alert
    score: int = 0
    severity: Severity = Severity.IGNORE
    reasons: list[str] = field(default_factory=list)


class Pipeline:
    def __init__(
        self,
        db: Database,
        rules: RuleBook,
        prefs: Callable[[], Preferences],
        *,
        ai: AiAssessor | None = None,
        ai_min_rule_score: int = 30,
        max_item_age: timedelta = timedelta(hours=3),
        metrics: Metrics | None = None,
        dedup: Deduplicator | None = None,
        market: "MarketFeedback | None" = None,
        portfolio: "PortfolioMatcher | None" = None,
    ):
        self.db = db
        self.rules = rules
        self.scorer = RuleScorer(rules)
        self.prefs = prefs
        self.ai = ai
        self.ai_min_rule_score = ai_min_rule_score
        self.max_item_age = max_item_age
        self.metrics = metrics or Metrics()
        self.dedup = dedup or Deduplicator()
        self.market = market
        self.portfolio = portfolio
        self._warm_up()

    def _warm_up(self) -> None:
        """Rebuild the dedup window from the database so restarts do not resend events."""
        since = datetime.now(timezone.utc) - self.dedup.window
        for row in self.db.recent_items(since):
            self.dedup.remember(
                row["id"],
                row["cluster_id"],
                row["source_id"],
                frozenset(row["tokens"].split()),
                datetime.fromisoformat(row["fetched_at"]),
            )

    async def process(self, raw_items: Iterable[RawItem], *, seed: bool = False) -> tuple[list[Alert], list[Decision]]:
        prefs = self.prefs()
        alerts: list[Alert] = []
        decisions: list[Decision] = []
        now = datetime.now(timezone.utc)

        for raw in raw_items:
            item = normalize(raw, now)
            self.metrics.inc("items_received")
            if self.db.has_item(item.id):
                self.metrics.inc("items_duplicate")
                continue
            result = self.dedup.check(item)
            if result.kind is DedupKind.EXACT:
                self.metrics.inc("items_duplicate")
                continue

            def record(score: int | None = None, severity: Severity | None = None) -> None:
                self.db.add_item(
                    item_id=item.id,
                    source_id=item.source_id,
                    title=item.title,
                    url=item.url,
                    tokens=item.tokens,
                    published_at=item.published_at,
                    fetched_at=item.fetched_at,
                    cluster_id=result.cluster_id,
                    score=score,
                    severity=severity.key if severity is not None else None,
                )

            if seed:
                record()
                decisions.append(Decision(item.id, item.title, "seed"))
                continue
            if now - item.published_at > self.max_item_age:
                record()
                self.metrics.inc("items_stale")
                decisions.append(Decision(item.id, item.title, "stale"))
                continue
            if result.kind is DedupKind.SAME_EVENT and self.db.cluster_notified(result.cluster_id):
                record()
                self.metrics.inc("items_same_event")
                decisions.append(Decision(item.id, item.title, "same_event"))
                continue

            extra_sources = max(0, len(result.cluster_sources) - 1)
            rule_result = self.scorer.score(item, prefs, extra_sources=extra_sources)
            enabled_topics = [t for t in rule_result.topics if prefs.topic_enabled(t)]
            match = self.portfolio.match(item) if self.portfolio is not None else None
            if rule_result.topics and not enabled_topics and not rule_result.profile_hits and match is None:
                record(rule_result.score, Severity.IGNORE)
                self.metrics.inc("items_filtered_topic")
                decisions.append(Decision(item.id, item.title, "filtered", rule_result.score, reasons=rule_result.reasons))
                continue

            event_type = rule_result.topics[0] if rule_result.topics else "other"
            if match is not None and (match.kind.id != "other" or not rule_result.topics):
                event_type = match.event_type
            reasons = list(rule_result.reasons)
            history_adjust = 0
            if self.market is not None and (rule_result.score > 0 or match is not None):
                history_adjust, why = self.market.adjustment(event_type, item.source_id)
                if history_adjust:
                    reasons.append(why)
            score = _clamp(rule_result.score + history_adjust)
            ai_result = None
            if self.ai is not None and prefs.ai_enabled and score >= self.ai_min_rule_score:
                ai_result = await self.ai.assess(item, rule_result, prefs, len(result.cluster_sources))
                self.metrics.inc("ai_cache_hits" if ai_result and ai_result.cached else "ai_calls")
            if ai_result is not None:
                score = _clamp(
                    round(AI_WEIGHT * ai_result.importance + (1 - AI_WEIGHT) * rule_result.score) + history_adjust
                )
                if ai_result.severity == "ignore":
                    score = min(score, prefs.important_threshold - 1)
                reasons.append(f"ai importance {ai_result.importance} ({ai_result.severity})")

            severity = prefs.severity_for(score)
            channel = "general"
            if match is not None:
                p_score = match.score(score)
                p_severity = prefs.portfolio_severity_for(p_score)
                reasons.append(f"portfolio {match.tickers} {match.kind.id} -> {p_score}")
                if p_severity > severity or (p_severity == severity and p_severity >= PUSH_SEVERITY):
                    channel, severity, score = "portfolio", p_severity, max(score, p_score)
            record(score, severity)
            self.db.annotate_item(
                item.id, source_name=item.source_name, summary=item.summary, topics=enabled_topics or rule_result.topics,
                event_type=event_type, portfolio=match is not None,
                ai_headline=ai_result.headline if ai_result else "", ai_summary=ai_result.summary if ai_result else "",
            )
            if self.market is not None:
                try:
                    self.market.track(item, event_type, severity, _ticker_assets(match))
                except Exception:  # the feedback loop must never block alerts
                    log.exception("reaction tracking failed")
            # Only urgent news arrive by themselves; everything else waits in the archive (/news).
            if severity < PUSH_SEVERITY:
                self.metrics.inc("items_below_threshold")
                decisions.append(Decision(item.id, item.title, "below_threshold", score, severity, reasons))
                continue

            topics = [t for t in (ai_result.topics if ai_result and ai_result.topics else enabled_topics)]
            if ai_result is not None and ai_result.headline:
                headline, summary, original = ai_result.headline, ai_result.summary, False
                affects = ai_result.affects if not ai_result.affects.is_empty() else rule_result.affects
                profile_impact = ai_result.profile_impact
            else:
                headline, original = item.title, True
                summary = item.summary
                if len(summary) > FALLBACK_SUMMARY_CHARS:
                    summary = summary[: FALLBACK_SUMMARY_CHARS - 1].rstrip() + "…"
                affects = rule_result.affects
                profile_impact = ""

            self.db.mark_notified(item.id)  # claims the cluster so other sources do not repeat it
            self.metrics.inc(f"alerts_{severity.key}")
            alerts.append(
                Alert(
                    item=item,
                    score=score,
                    severity=severity,
                    topics=topics,
                    headline=headline,
                    summary=summary,
                    affects=affects,
                    profile_impact=profile_impact,
                    extra_sources=extra_sources,
                    ai_used=ai_result is not None,
                    original_language=original,
                    event_type=event_type,
                    history=self.market.hint(event_type) if self.market is not None else None,
                    portfolio=match,
                    channel=channel,
                )
            )
            decisions.append(Decision(item.id, item.title, "alert", score, severity, reasons))
            log.info(
                "alert",
                extra={"item": item.id, "score": score, "severity": severity.key, "source": item.source_id},
            )
        return alerts, decisions


def _clamp(score: float) -> int:
    return int(max(0, min(100, round(score))))


def _ticker_assets(match) -> list:
    """The companies themselves, as price series to watch (at most two, direct holdings first)."""
    if match is None:
        return []
    from ..market.assets import Asset

    seen, assets = set(), []
    for e in sorted(match.exposures, key=lambda e: bool(e.via)):
        if e.ticker in seen or len(assets) >= 2:
            continue
        seen.add(e.ticker)
        assets.append(Asset(id=f"T:{e.ticker}", label=e.ticker, provider="yahoo", symbol=e.symbol or e.ticker,
                            kind="stock", delay_minutes=2))
    return assets
