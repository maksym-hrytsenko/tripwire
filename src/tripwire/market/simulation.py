"""Offline demo of the feedback loop: simulated news at past times, simulated prices with shocks,
then measurement, statistics and the resulting score adjustments. No network.

Scenario field `market` ({"SPX": -1.2}) sets the shock in percent over ten minutes after the news;
without it scenarios the rules rate 🔴 move their first watched asset by 1 %, 🟠 by 0.4 %, others
not at all.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..models import RawItem
from ..pipeline.normalize import normalize
from ..pipeline.rules import RuleBook, RuleScorer
from ..preferences import Preferences
from ..sources.simulator import Scenario
from ..storage.db import Database
from .assets import AssetCatalog
from .feedback import MarketFeedback
from .prices import ProviderRouter, SimulatedPrices
from .stats import ImpactStats
from .tracker import ReactionTracker, TrackedEvent

DEFAULT_SHOCK = {"urgent": 1.0, "important": 0.4}


@dataclass
class SimulatedEvent:
    title: str
    event_type: str
    source_id: str
    at: datetime
    shocks: dict[str, float]


@dataclass
class MarketSimulation:
    feedback: MarketFeedback
    prices: SimulatedPrices
    events: list[SimulatedEvent] = field(default_factory=list)


def _weekday_slots(now: datetime, count: int) -> list[datetime]:
    """One slot per weekday during the US session (14:40–19:40 UTC), newest first, at least 2 days back."""
    slots = []
    day = (now - timedelta(days=2)).replace(hour=14, minute=40, second=0, microsecond=0)
    while len(slots) < count:
        if day.weekday() < 5:
            slots.append(day + timedelta(minutes=(len(slots) * 47) % 300))
        day -= timedelta(days=1)
    return slots


async def simulate_market(scenarios: list[Scenario], rules: RuleBook, catalog: AssetCatalog, *,
                          windows: list[str], repeats: int = 2, seed: int = 7, z_threshold: float = 2.0,
                          db: Database | None = None, now: datetime | None = None) -> MarketSimulation:
    now = now or datetime.now(timezone.utc)
    db = db or Database(":memory:")
    session = {a.symbol for a in catalog.assets.values() if not a.around_the_clock}
    bases = {a.symbol: 4.0 for a in catalog.assets.values() if a.measure == "diff"}  # yields around 4 %
    prices = SimulatedPrices(seed=seed, session_symbols=session, bases=bases,
                             origin=(now - timedelta(days=130)).replace(hour=0, minute=0))
    router = ProviderRouter({"yahoo": prices, "binance": prices})
    tracker = ReactionTracker(db, router, windows, clock=lambda: now)
    stats = ImpactStats(db, windows=windows, z_threshold=z_threshold, ttl_seconds=0)
    feedback = MarketFeedback(catalog, tracker, stats)
    sim = MarketSimulation(feedback, prices)

    scorer = RuleScorer(rules)
    prefs = Preferences()
    usable = [s for s in scenarios if s.expect != "duplicate"]
    slots = _weekday_slots(now, len(usable) * repeats)
    for rep in range(repeats):
        for i, scenario in enumerate(usable):
            at = slots[rep * len(usable) + i]
            item = normalize(RawItem(**{**scenario.item.__dict__, "published_at": at,
                                        "external_id": f"{scenario.item.external_id}-{rep}",
                                        "url": f"{scenario.item.url}?rep={rep}"}), now)
            item.published_at = at
            result = scorer.score(item, prefs)
            event_type = result.topics[0] if result.topics else "other"
            assets = catalog.for_event(event_type)
            shocks = dict(scenario.market)
            level = prefs.severity_for(result.score).key  # how strong the event is by the rules
            if not shocks and level in DEFAULT_SHOCK and assets:
                shocks = {assets[0].id: DEFAULT_SHOCK[level]}
            for asset_id, pct in shocks.items():
                asset = catalog.get(asset_id)
                if asset is not None:
                    prices.shock(asset.symbol, at, pct)
            tracker.schedule(TrackedEvent(item.id, event_type, item.source_id, item.title, at), assets)
            sim.events.append(SimulatedEvent(item.title, event_type, item.source_id, at, shocks))

    while await tracker.process_due(now):
        pass
    stats.invalidate()
    return sim
