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
    from ..crypto.events import CryptoClassifier, CryptoSignal
    from ..market.feedback import MarketFeedback
    from ..portfolio.matcher import PortfolioMatcher

log = logging.getLogger(__name__)

PUSH_SEVERITY = Severity.URGENT  # only crypto events and portfolio catastrophes reach it (docs/CRYPTO_URGENT.md)
CATASTROPHE_BONUS = 15  # bankruptcy, fraud, trading halt... (portfolio.events.CATASTROPHE)
AI_WEIGHT = 0.75  # final score = 0.75 * AI importance + 0.25 * rule score
FALLBACK_SUMMARY_CHARS = 350


@dataclass
class Decision:
    """Why an item was or was not alerted (used by the simulator and logs)."""

    item_id: str
    title: str
    outcome: str  # duplicate | same_event | stale | seed | filtered | below_threshold | rate_limited | merged | alert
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
        crypto: "CryptoClassifier | None" = None,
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
        self.crypto = crypto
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
            if self.crypto is not None and prefs.crypto_enabled:
                signal = self.crypto.classify(item.text, prefs.crypto_coins, official=item.official)
                if signal is not None and self.market is not None:
                    # Live feedback: crypto types that keep (not) moving prices gain (lose) up to ±15.
                    adjust, adjust_why = self.market.adjustment(signal.event_type, item.source_id)
                    if adjust:
                        signal.score = _clamp(signal.score + adjust)
                        signal.reasons.append(adjust_why)
                if signal is not None and signal.score < self.crypto.important_threshold:
                    signal = None
            crypto_candidate = signal is not None and signal.can_be_urgent(prefs.crypto_urgent_threshold)
            ai_result = None
            if self.ai is not None and prefs.ai_enabled and (score >= self.ai_min_rule_score or crypto_candidate):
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
                reasons.append("crypto " + ", ".join(signal.reasons) + f" -> {signal.score}")
                severity, score = max(severity, Severity.IMPORTANT), max(score, signal.score)
                if crypto_candidate:
                    channel, severity, why = "crypto", Severity.URGENT, crypto_reason(signal)
                    gate_key, gate_coins = signal.key, signal.coins

            merge_into = None
            outcome = "alert"
            if signal is not None and channel != "crypto" and channel != "portfolio":
                related = self.gate.merge_if_related(
                    key=signal.key, event_type=signal.event_type, coins=signal.coins, tokens=item.tokens,
                    line=f"{item.source_name}: {item.title}", now=now,
                    merge_window=timedelta(hours=prefs.urgent_merge_hours))
                if related is not None:  # a follow-up of a pushed event: appended, never a new push
                    severity, merge_into, outcome = max(severity, Severity.IMPORTANT), related, "merged"
                    reasons.append("urgent gate: follow-up of an event already sent")
            if severity >= PUSH_SEVERITY and merge_into is None:
                decision = self.gate.admit(
                    item_id=item.id, key=gate_key, event_type=event_type, coins=gate_coins, tokens=item.tokens,
                    line=f"{item.source_name}: {item.title}", now=now, daily_limit=prefs.urgent_daily_limit,
                    min_interval=timedelta(minutes=prefs.urgent_min_interval_minutes),
                    merge_window=timedelta(hours=prefs.urgent_merge_hours),
                )
                if decision.action == "limited":
                    severity, outcome = Severity.IMPORTANT, "rate_limited"
                    reasons.append(f"urgent gate: {decision.reason}")
                    self.metrics.inc("urgent_rate_limited")
                elif decision.action == "merge":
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
                    self.market.track(item, event_type, severity, _ticker_assets(match))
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
                    coins=list(gate_coins) if channel == "crypto" else [],
                    label=signal.type.label_uk if channel == "crypto" and signal is not None else "",
                    merge_into=merge_into,
                )
            )
            decisions.append(Decision(item.id, item.title, outcome, score, severity, reasons))
            log.info(
                "alert",
                extra={"item": item.id, "score": score, "severity": severity.key, "source": item.source_id},
            )
        return alerts, decisions


def crypto_reason(signal: "CryptoSignal") -> str:
    """Why this crypto item is urgent: its type, and what such events did to prices before."""
    parts = [f"«{signal.type.label_uk}»"]
    if signal.amount_usd >= 1e8:
        amount = signal.amount_usd
        parts.append(f"${amount / 1e9:.1f} млрд" if amount >= 1e9 else f"${amount / 1e6:.0f} млн")
    text = "Чому терміново: " + ", ".join(parts) + f" ({', '.join(signal.coins)})."
    h = signal.type.history
    if signal.type.why:
        text += " " + signal.type.why + " Це статистика минулого, не прогноз."
    elif h.events:
        text += (f" У дослідженні {h.period} такі події ({h.events}) рухали BTC за 1 год у медіані на "
                 f"±{h.median_1h:.1f}%, різкий рух у {h.significant_share * 100:.0f}% випадків.")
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
