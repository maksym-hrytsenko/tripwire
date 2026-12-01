"""RSS/Atom source with conditional GET (ETag / If-Modified-Since) to keep polling cheap."""

from __future__ import annotations

import asyncio
import calendar
import time
from datetime import datetime, timezone
from typing import Any

import feedparser
import httpx

from ..config import Settings
from ..models import RawItem
from .base import FetchResult, SourceInfo, SourceState, register


def _entry_time(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
    return None


def parse_feed(info: SourceInfo, content: bytes, *, trust_dates: bool = True) -> list[RawItem]:
    parsed = feedparser.parse(content)
    items: list[RawItem] = []
    for entry in parsed.entries:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue
        summary = entry.get("summary") or entry.get("description") or ""
        items.append(
            RawItem(
                source_id=info.id,
                source_name=info.name,
                title=title,
                url=link,
                summary=summary,
                published_at=_entry_time(entry) if trust_dates else None,
                external_id=entry.get("id") or entry.get("guid"),
                official=info.official,
                weight=info.weight,
            )
        )
    return items


# A CDN edge sometimes answers a feed that works with a stray 404 or 5xx (federalreserve.gov: about one request
# in a hundred, single, never twice in a row). One retry past the edge cache, a moment later, hides that blip;
# a feed that is really gone still fails on the retry and is reported.
TRANSIENT = {404, 500, 502, 503, 504}
RETRY_DELAY = 2.0


class RssSource:
    def __init__(self, info: SourceInfo, url: str, *, trust_dates: bool = True, retry_delay: float = RETRY_DELAY):
        self.info = info
        self.url = url
        # Some feeds carry wrong or very old dates; then the fetch time is used instead.
        self.trust_dates = trust_dates
        self.retry_delay = retry_delay

    async def fetch(self, client: httpx.AsyncClient, state: SourceState) -> FetchResult:
        headers = {"Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"}
        if state.etag:
            headers["If-None-Match"] = state.etag
        if state.last_modified:
            headers["If-Modified-Since"] = state.last_modified
        response = await client.get(self.url, headers=headers)
        if response.status_code in TRANSIENT:
            await asyncio.sleep(self.retry_delay)
            response = await client.get(self.url, headers=headers, params={"_": str(int(time.time()))})
        if response.status_code == 304:
            return FetchResult(state=state, not_modified=True)
        response.raise_for_status()
        new_state = SourceState(
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
            cursor=state.cursor,
        )
        return FetchResult(items=parse_feed(self.info, response.content, trust_dates=self.trust_dates), state=new_state)


@register("rss")
def _factory(info: SourceInfo, entry: dict[str, Any], settings: Settings) -> RssSource:
    return RssSource(info, entry["url"], trust_dates=bool(entry.get("trust_dates", True)))
