"""Delivery policy: severity -> sound/silent, quiet hours, pause, rate limiting, quiet-hours digest."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from ..models import Alert, Severity
from ..monitoring.metrics import Metrics
from ..pipeline.rules import RuleBook
from ..preferences import Preferences
from ..storage.db import Database
from .formatter import format_alert, format_digest

log = logging.getLogger(__name__)

MIN_INTERVAL = 1.05  # Telegram: about one message per second in a single chat


class Sender(Protocol):
    async def send_message(self, chat_id: int, text: str, *, silent: bool = False, **kwargs) -> object: ...


class Notifier:
    def __init__(
        self,
        sender: Sender,
        owner_id: int,
        rules: RuleBook,
        prefs: Callable[[], Preferences],
        db: Database,
        *,
        tz: str = "Europe/Kyiv",
        metrics: Metrics | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.sender = sender
        self.owner_id = owner_id
        self.rules = rules
        self.prefs = prefs
        self.db = db
        self.tz = tz
        self.metrics = metrics or Metrics()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = asyncio.Lock()
        self._last_sent = 0.0

    def local_now(self) -> datetime:
        return self._clock().astimezone(ZoneInfo(self.tz))

    async def _send(self, text: str, *, silent: bool) -> None:
        async with self._lock:
            wait = MIN_INTERVAL - (time.monotonic() - self._last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            await self.sender.send_message(self.owner_id, text, silent=silent)
            self._last_sent = time.monotonic()
            self.metrics.inc("messages_sent")
            self.metrics.touch("last_message")

    async def send_text(self, text: str, *, silent: bool = True) -> None:
        """Service messages (tax reminders): paused means paused, quiet hours hold nothing here."""
        if self.prefs().paused:
            return
        await self._send(text, silent=silent)

    def _defer(self, alert: Alert) -> None:
        self.db.defer(
            {
                "headline": alert.headline,
                "url": alert.item.url,
                "severity": alert.severity.key,
                "published_at": alert.item.published_at.isoformat(),
                "source": alert.item.source_name,
            }
        )
        self.metrics.inc("alerts_deferred")

    async def deliver(self, alerts: list[Alert]) -> None:
        prefs = self.prefs()
        now = self.local_now()
        for alert in sorted(alerts, key=lambda a: (-a.severity, -a.score)):
            # Portfolio news follow their own quiet hours.
            quiet = prefs.in_portfolio_quiet_hours(now) if alert.channel == "portfolio" else prefs.in_quiet_hours(now)
            if prefs.paused:
                self.metrics.inc("alerts_dropped_paused")
                continue
            if alert.severity >= Severity.URGENT:
                if quiet and prefs.urgent_in_quiet == "hold":
                    self._defer(alert)
                    continue
                silent = quiet and prefs.urgent_in_quiet == "silent"
            else:
                if quiet:
                    self._defer(alert)
                    continue
                silent = True
            text = format_alert(alert, self.rules, lang=prefs.lang, tz=self.tz)
            try:
                await self._send(text, silent=silent)
            except Exception:
                self.metrics.inc("delivery_errors")
                log.exception("delivery failed", extra={"item": alert.item.id})

    async def flush_deferred(self) -> int:
        """Send one digest with everything held during quiet hours, once they are over."""
        prefs = self.prefs()
        now = self.local_now()
        if prefs.paused or prefs.in_quiet_hours(now) or prefs.in_portfolio_quiet_hours(now) \
                or self.db.deferred_count() == 0:
            return 0
        entries = self.db.take_deferred()
        for start in range(0, len(entries), 25):
            chunk = entries[start : start + 25]
            await self._send(format_digest(chunk, lang=prefs.lang, tz=self.tz), silent=True)
        return len(entries)
