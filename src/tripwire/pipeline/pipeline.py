"""Pipeline: normalize -> dedup -> rules -> (AI) -> severity -> Alert."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Iterable

from ..models import Affects, Alert, RawItem, Severity
from ..monitoring.metrics import Metrics
from ..preferences import Preferences
from ..storage.db import Database
from .ai import AiAssessor
from .dedup import Deduplicator, DedupKind
from .gate import UrgentGate
from .normalize import normalize
from .rules import RuleBook, RuleScorer

if TYPE_CHECKING:
    from ..urgent.events import EventSignal
    from ..urgent.filter import UrgentFilter
    from ..market.feedback import MarketFeedback
    from ..portfolio.matcher import PortfolioMatcher

log = logging.getLogger(__name__)

PUSH_SEVERITY = Severity.URGENT  # only market movers and portfolio catastrophes reach it (docs/URGENT_STUDY.md)
CATASTROPHE_BONUS = 15  # bankruptcy, fraud, trading halt... (portfolio.events.CATASTROPHE)
AI_WEIGHT = 0.75  # final score = 0.75 * AI importance + 0.25 * rule score
FALLBACK_SUMMARY_CHARS = 350


@dataclass
class Decision:
    """Why an item was or was not alerted (used by the simulator and logs)."""

    item_id: str
    title: str
    outcome: str  # duplicate | same_event | stale | seed | filtered | below_threshold | ai_rejected | merged | alert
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
        urgent: "UrgentFilter | None" = None,
        gate: UrgentGate | None = None,
        clock: Callable[[], datetime] | None = None,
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
        self.urgent = urgent
        self.gate = gate or UrgentGate(db)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._warm_up()

    def _warm_up(self) -> None:
        """Rebuild the dedup window from the database so restarts do not resend events."""
        since = self.clock() - self.dedup.window
        for row in self.db.recent_items(since):
            self.dedup.remember(
                row["id"],
                row["cluster_id"],
                row["source_id"],
                frozenset(row["tokens"].split()),
                datetime.fromisoformat(row["fetched_at"]),
            )

    def _signal_assets(self, signal: "EventSignal") -> list:
        """The watched assets an urgent event can move, as price series for the feedback loop."""
        from ..market.assets import Asset

        out = []
        for a in self.urgent.watched(signal.assets) if self.urgent is not None else []:
            crypto = a.kind == "crypto"
            out.append(Asset(id=f"U:{a.symbol}", label=a.symbol, provider=a.provider, symbol=a.ticker,
                             kind="crypto" if crypto else "stock", delay_minutes=1 if crypto else 2,
                             around_the_clock=crypto))
        return out[:3]

    async def process(self, raw_items: Iterable[RawItem], *, seed: bool = False) -> tuple[list[Alert], list[Decision]]:
        prefs = self.prefs()
        alerts: list[Alert] = []
        decisions: list[Decision] = []
        now = self.clock()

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
            refuted = self.gate.refuted_by(item.title, item.tokens, now) if self.urgent is not None else None
            if refuted is not None:
                # A denial of an urgent event already pushed: a reply under that message, not a new event.
                record(0, Severity.IMPORTANT)
                self.metrics.inc("alerts_refutation")
                decisions.append(Decision(item.id, item.title, "refutation", 0))
                alerts.append(Alert(item=item, score=0, severity=Severity.URGENT, topics=[], headline=item.title,
                                    summary="", affects=Affects(), refutes=refuted))
                continue
            if result.kind is DedupKind.SAME_EVENT and self.db.cluster_notified(result.cluster_id):
                record()
                self.metrics.inc("items_same_event")
                decisions.append(Decision(item.id, item.title, "same_event"))
                # The same event from another source: one more line in the message already sent.
                pushed = self.db.notified_in_cluster(result.cluster_id)
                target = self.gate.relate(pushed, f"{item.source_name}: {item.title}") if pushed else None
                if target is not None:
                    alerts.append(Alert(item=item, score=0, severity=Severity.URGENT, topics=[], headline=item.title,
                                        summary="", affects=Affects(), merge_into=target))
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
            signal = None
            if self.urgent is not None and prefs.urgent_enabled:
                # Levels 1 and 2: rules, then similarity to the headlines that moved prices in the study.
                signal = self.urgent.evaluate(item.text, item.title, prefs.urgent_assets, official=item.official)
                if signal is not None and self.market is not None:
                    # Live feedback: types that keep (not) moving prices gain (lose) up to ±15.
                    adjust, adjust_why = self.market.adjustment(signal.event_type, item.source_id)
                    if adjust:
                        signal.score = _clamp(signal.score + adjust)
                        signal.reasons.append(adjust_why)
                if signal is not None and signal.score < self.urgent.important_threshold:
                    signal = None
            candidate = signal is not None and signal.can_be_urgent(prefs.urgent_event_threshold)
            check = None
            if candidate and self.ai is not None and prefs.ai_enabled and prefs.urgent_ai_verify:
                # Level 3: the model sees the headline and a short excerpt and confirms the event.
                check = await self.ai.verify_urgent(item, signal.type.label_uk, signal.assets, prefs)
                self.metrics.inc("ai_cache_hits" if check and check.cached else "ai_verify_calls")
                if check is not None and not check.urgent:
                    candidate = False
                    reasons.append(f"ai: not urgent ({check.reason})")
                    self.metrics.inc("urgent_ai_rejected")
            ai_result = None
            if self.ai is not None and prefs.ai_enabled and score >= self.ai_min_rule_score and not candidate:
                ai_result = await self.ai.assess(item, rule_result, prefs, len(result.cluster_sources))
                self.metrics.inc("ai_cache_hits" if ai_result and ai_result.cached else "ai_calls")
            if ai_result is not None:
                score = _clamp(
                    round(AI_WEIGHT * ai_result.importance + (1 - AI_WEIGHT) * rule_result.score) + history_adjust
                )
                if ai_result.severity == "ignore":
                    score = min(score, prefs.important_threshold - 1)
                reasons.append(f"ai importance {ai_result.importance} ({ai_result.severity})")

            # General news only sort the archive: they are never urgent by themselves.
            severity = min(prefs.severity_for(score), Severity.IMPORTANT)
            channel, why = "general", ""
            gate_key, gate_coins = "", []
            if match is not None:
                p_score = match.score(score)
                catastrophe = _catastrophe(item.text)
                if catastrophe:
                    p_score += CATASTROPHE_BONUS
                reasons.append(f"portfolio {match.tickers} {match.kind.id}{' catastrophe' if catastrophe else ''}"
                               f" -> {p_score}")
                share = _direct_share(match)
                if (prefs.portfolio_push_enabled and catastrophe and p_score >= prefs.portfolio_push_threshold
                        and share >= prefs.portfolio_push_min_weight):
                    channel, severity, score = "portfolio", Severity.URGENT, max(score, p_score)
                    why = portfolio_reason(match, share)
                    gate_key, gate_coins = f"{match.kind.id}:{','.join(match.tickers)}", match.tickers
                else:
                    p_severity = min(prefs.portfolio_severity_for(p_score), Severity.IMPORTANT)
                    if p_severity >= severity:
                        severity, score = p_severity, max(score, p_score)
            if signal is not None and channel != "portfolio":
                event_type = signal.event_type
                reasons.append("urgent " + ", ".join(signal.reasons) + f" -> {signal.score}")
                severity, score = max(severity, Severity.IMPORTANT), max(score, signal.score)
                if candidate:
                    channel, severity, why = "market", Severity.URGENT, urgent_reason(signal)
                    gate_key, gate_coins = signal.key, signal.assets

            merge_into = None
            outcome = "alert" if not (check is not None and not check.urgent) else "ai_rejected"
            if signal is not None and channel != "market" and channel != "portfolio":
                related = self.gate.merge_if_related(
                    key=signal.key, event_type=signal.event_type, coins=signal.assets, tokens=item.tokens,
                    line=f"{item.source_name}: {item.title}", now=now,
                    merge_window=timedelta(hours=prefs.urgent_merge_hours))
                if related is not None:  # a follow-up of a pushed event: appended, never a new push
                    severity, merge_into, outcome = max(severity, Severity.IMPORTANT), related, "merged"
                    reasons.append("urgent gate: follow-up of an event already sent")
            if severity >= PUSH_SEVERITY and merge_into is None:
                decision = self.gate.admit(
                    item_id=item.id, key=gate_key, event_type=event_type, coins=gate_coins, tokens=item.tokens,
                    line=f"{item.source_name}: {item.title}", now=now,
                    merge_window=timedelta(hours=prefs.urgent_merge_hours),
                )
                if decision.action == "merge":
                    merge_into, outcome = decision.target, "merged"
                    reasons.append(f"urgent gate: {decision.reason}")
            record(score, severity)
            self.db.annotate_item(
                item.id, source_name=item.source_name, summary=item.summary, topics=enabled_topics or rule_result.topics,
                event_type=event_type, portfolio=match is not None,
                ai_headline=ai_result.headline if ai_result else "", ai_summary=ai_result.summary if ai_result else "",
            )
            if self.market is not None:
                try:
                    extra = _ticker_assets(match) or (self._signal_assets(signal) if signal is not None else [])
                    self.market.track(item, event_type, severity, extra)
                except Exception:  # the feedback loop must never block alerts
                    log.exception("reaction tracking failed")
            # Only urgent news arrive by themselves; everything else waits in the archive (/news).
            if severity < PUSH_SEVERITY:
                if merge_into is not None:
                    alerts.append(Alert(item=item, score=score, severity=Severity.URGENT, topics=[], headline=item.title,
                                        summary="", affects=Affects(), merge_into=merge_into))
                self.metrics.inc("items_below_threshold")
                decisions.append(Decision(item.id, item.title, outcome if outcome != "alert" else "below_threshold",
                                          score, severity, reasons))
                continue

            topics = [t for t in (ai_result.topics if ai_result and ai_result.topics else enabled_topics)]
            if check is not None and check.summary and channel == "market":
                headline, summary, original = check.summary, "", False
                affects, profile_impact = rule_result.affects, ""
            elif ai_result is not None and ai_result.headline:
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
            self.metrics.inc("alerts_merged_into_earlier" if merge_into is not None else f"alerts_{severity.key}")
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
                    why=why,
                    assets=list(gate_coins) if channel == "market" else [],
                    label=signal.type.label_uk if channel == "market" and signal is not None else "",
                    direction=dict(check.direction) if check is not None and channel == "market" else {},
                    impact=check.impact if check is not None and channel == "market" else "",
                    merge_into=merge_into,
                )
            )
            decisions.append(Decision(item.id, item.title, outcome, score, severity, reasons))
            log.info(
                "alert",
                extra={"item": item.id, "score": score, "severity": severity.key, "source": item.source_id},
            )
        return alerts, decisions


def urgent_reason(signal: "EventSignal") -> str:
    """Why this item is urgent: its type, and what such events did to prices in the study."""
    parts = [f"«{signal.type.label_uk}»"]
    if signal.amount_usd >= 1e8:
        amount = signal.amount_usd
        parts.append(f"${amount / 1e9:.1f} млрд" if amount >= 1e9 else f"${amount / 1e6:.0f} млн")
    if getattr(signal, "surprise", ""):
        parts.append(signal.surprise)
    text = "Чому терміново: " + ", ".join(parts) + f" ({', '.join(signal.assets)})."
    if signal.type.why:
        text += " " + signal.type.why + " Це статистика минулого, не прогноз."
    return text


def portfolio_reason(match, share: float) -> str:
    tickers = ", ".join(match.tickers[:3])
    return (f"Чому терміново: катастрофа компанії ({match.kind.label('uk').lower()}) у {tickers}, "
            f"пряма позиція ≈ {share:.1f}% портфеля.")


def _direct_share(match) -> float:
    shares = [e.portfolio_share or 0.0 for e in match.exposures if not e.via]
    return max(shares, default=0.0)


def _catastrophe(text: str) -> bool:
    from ..portfolio.events import CATASTROPHE

    return any(p.search(text) for p in CATASTROPHE)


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
