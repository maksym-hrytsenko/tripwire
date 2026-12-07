"""Delivery policy: severity -> sound/silent, quiet hours, pause, rate limiting, quiet-hours digest."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timezone
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from ..models import Alert, Severity
from ..monitoring.metrics import Metrics
from ..pipeline.gate import UrgentGate
from ..pipeline.rules import RuleBook
from ..preferences import Preferences
from ..storage.db import Database
from ..webapp import page_url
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
        gate: UrgentGate | None = None,
        analytics_url: str | None = None,
    ):
        self.sender = sender
        self.owner_id = owner_id
        self.rules = rules
        self.prefs = prefs
        self.db = db
        self.tz = tz
        self.metrics = metrics or Metrics()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.gate = gate or UrgentGate(db)
        self.analytics_url = analytics_url
        self.on_urgent: Callable[[Alert], None] | None = None  # e.g. measure the real price impact afterwards
        self._lock = asyncio.Lock()
        self._last_sent = 0.0

    def local_now(self) -> datetime:
        return self._clock().astimezone(ZoneInfo(self.tz))

    def chart_markup(self, alert: Alert) -> dict | None:
        """A button that opens the analytics page at the moment of an urgent market event."""
        if not self.analytics_url or alert.channel != "market" or not alert.assets:
            return None
        asset = next((a for a in alert.assets if a in ("BTC", "ETH", "NVDA")), None)
        if asset is None:
            return None
        url = page_url(self.analytics_url, asset=asset, at=int(alert.item.published_at.timestamp()))
        return {"inline_keyboard": [[{"text": "📈 Графік", "web_app": {"url": url}}]]}

    async def _send(self, text: str, *, silent: bool, reply_markup: dict | None = None) -> object:
        async with self._lock:
            wait = MIN_INTERVAL - (time.monotonic() - self._last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            if reply_markup:
                result = await self.sender.send_message(self.owner_id, text, silent=silent, reply_markup=reply_markup)
            else:
                result = await self.sender.send_message(self.owner_id, text, silent=silent)
            self._last_sent = time.monotonic()
            self.metrics.inc("messages_sent")
            self.metrics.touch("last_message")
            return result

    async def _merge(self, alert: Alert) -> None:
        """Another source about an event already pushed: edit that message, no new notification."""
        record = self.gate.record(alert.merge_into["item_id"]) if alert.merge_into else None
        if not record or not record.get("message_id") or not hasattr(self.sender, "edit_message"):
            self.metrics.inc("alerts_merged_unsent")
            return
        lines = [f"• {html.escape(line[:200], quote=False)}" for line in record.get("related", [])[-8:]]
        text = record["text"] + "\n\n➕ <b>Також про цю подію</b>:\n" + "\n".join(lines)
        try:
            await self.sender.edit_message(self.owner_id, record["message_id"], text[:4000], record.get("markup"))
            self.metrics.inc("alerts_merged")
        except Exception:
            log.warning("merge edit failed", extra={"item": alert.item.id})

    async def _refutation(self, alert: Alert, *, silent: bool) -> None:
        """A denial of an urgent event already pushed: a reply to that message, so the two stay together."""
        source = html.escape(alert.item.source_name, quote=False)
        text = (f"⚠️ <b>Можливе спростування</b> події вище\n"
                f"<a href=\"{html.escape(alert.item.url)}\">{html.escape(alert.item.title[:300], quote=False)}</a> — {source}")
        async with self._lock:
            wait = MIN_INTERVAL - (time.monotonic() - self._last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                await self.sender.send_message(self.owner_id, text, silent=silent,
                                               reply_to=alert.refutes.get("message_id"))
                self.metrics.inc("refutations_sent")
            except Exception:
                self.metrics.inc("delivery_errors")
                log.warning("refutation delivery failed", extra={"item": alert.item.id})
            self._last_sent = time.monotonic()

    async def send_text(self, text: str, *, silent: bool = True) -> None:
        """Service messages (tax reminders): paused means paused, quiet hours hold nothing here."""
        if self.prefs().paused:
            return
        await self._send(text, silent=silent)

    async def send_price_alert(self, text: str, *, asset: str, at: datetime) -> bool:
        """A sharp price move, under the same switches as urgent news. False: not delivered, try again."""
        prefs = self.prefs()
        if prefs.paused or not prefs.news_enabled:
            return True
        quiet = prefs.in_quiet_hours(self.local_now())
        if quiet and prefs.urgent_in_quiet == "hold":
            self.db.defer({"headline": text.split("\n")[2], "url": "", "severity": Severity.URGENT.key,
                           "published_at": at.isoformat(), "source": "Ціна"})
            return True
        markup = None
        if self.analytics_url and asset in ("BTC", "ETH", "NVDA"):
            url = page_url(self.analytics_url, asset=asset, at=int(at.timestamp()))
            markup = {"inline_keyboard": [[{"text": "📈 Графік", "web_app": {"url": url}}]]}
        try:
            await self._send(text, silent=quiet and prefs.urgent_in_quiet == "silent", reply_markup=markup)
        except Exception:
            self.metrics.inc("delivery_errors")
            log.exception("price alert delivery failed")
            return False
        self.metrics.inc("price_alerts")
        return True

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
            if not prefs.news_enabled:  # /news off: no news messages at all, service messages still come
                self.metrics.inc("alerts_dropped_news_off")
                continue
            if alert.merge_into is not None:
                await self._merge(alert)
                continue
            if alert.refutes is not None:
                await self._refutation(alert, silent=quiet and prefs.urgent_in_quiet != "sound")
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
            markup = self.chart_markup(alert) if alert.severity >= Severity.URGENT else None
            try:
                result = await self._send(text, silent=silent, reply_markup=markup)
                if alert.severity >= Severity.URGENT:
                    message_id = result.get("message_id") if isinstance(result, dict) else None
                    self.gate.attach_message(alert.item.id, message_id, text, markup)
                    if self.on_urgent is not None:
                        try:
                            self.on_urgent(alert)
                        except Exception:
                            log.exception("impact scheduling failed")
            except Exception:
                self.metrics.inc("delivery_errors")
                log.exception("delivery failed", extra={"item": alert.item.id})

    async def flush_deferred(self) -> int:
        """Send one digest with everything held during quiet hours, once they are over."""
        prefs = self.prefs()
        now = self.local_now()
        if not prefs.news_enabled and self.db.deferred_count():
            self.db.take_deferred()  # news held before /news off are dropped, not sent once news are back on
            return 0
        if prefs.paused or prefs.in_quiet_hours(now) or prefs.in_portfolio_quiet_hours(now) \
                or self.db.deferred_count() == 0:
            return 0
        entries = self.db.take_deferred()
        for start in range(0, len(entries), 25):
            chunk = entries[start : start + 25]
            await self._send(format_digest(chunk, lang=prefs.lang, tz=self.tz), silent=True)
        return len(entries)
