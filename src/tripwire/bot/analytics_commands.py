"""/analytics: the interactive page with BTC, ETH and NVDA charts, sharp moves and their news (docs/ANALYTICS.md)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from ..webapp import LINK_DAYS, REVOKED_KEY, page_url
from . import texts

if TYPE_CHECKING:
    from .handlers import Reply


class AnalyticsCommands:
    def cmd_analytics(self, args: str) -> "Reply":
        from .handlers import Reply

        if not self.analytics_url:
            return Reply(texts.ANALYTICS_OFF)
        if args.strip().lower() == "revoke":
            self.db.set_json(REVOKED_KEY, int(time.time()))
            return Reply(texts.ANALYTICS_REVOKED)
        keyboard = [[("📈 Відкрити аналітику", "webapp:" + page_url(self.analytics_url))]]
        if self.analytics_link is not None:
            browser = page_url(self.analytics_url, token=self.analytics_link())
            keyboard.append([(f"🌐 У браузері (посилання на {LINK_DAYS} днів)", "url:" + browser)])
        return Reply(texts.ANALYTICS, keyboard)
