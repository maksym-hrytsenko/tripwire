"""The feedback loop as the pipeline sees it: adjust scores, track reactions, add history hints."""

from __future__ import annotations

from ..models import NewsItem, Severity
from .assets import Asset, AssetCatalog
from .stats import HistoryHint, ImpactStats
from .tracker import ReactionTracker, TrackedEvent


class MarketFeedback:
    def __init__(self, catalog: AssetCatalog, tracker: ReactionTracker, stats: ImpactStats, *,
                 track_min_severity: Severity = Severity.IMPORTANT):
        self.catalog = catalog
        self.tracker = tracker
        self.stats = stats
        self.track_min_severity = track_min_severity

    def adjustment(self, event_type: str, source_id: str) -> tuple[int, str]:
        return self.stats.adjustment(event_type, source_id)

    def hint(self, event_type: str) -> HistoryHint | None:
        return self.stats.hint(event_type)

    def track(self, item: NewsItem, event_type: str, severity: Severity, extra_assets: list[Asset] | None = None) -> int:
        """Schedule reaction measurements for items important enough to matter, pushed or not.

        Tracking also the items held back by the minimal mode keeps the statistics from only ever
        seeing events that already passed the filter.
        """
        if severity < self.track_min_severity and not extra_assets:
            return 0
        assets = self.catalog.for_event(event_type.split(":")[0], extra_assets)
        event = TrackedEvent(item.id, event_type, item.source_id, item.title, item.published_at)
        return self.tracker.schedule(event, assets)
