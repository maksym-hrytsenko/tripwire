"""Finnhub market news (free key, 60 calls/min). Uses minId so each poll returns only new items."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from ..config import Settings
from ..models import RawItem
from .base import FetchResult, SourceInfo, SourceState, register

API_URL = "https://finnhub.io/api/v1/news"


def parse_news(info: SourceInfo, payload: list[dict[str, Any]]) -> tuple[list[RawItem], int | None]:
    items: list[RawItem] = []
    max_id: int | None = None
    for row in payload:
        news_id = row.get("id")
        if isinstance(news_id, int):
            max_id = news_id if max_id is None else max(max_id, news_id)
        headline = (row.get("headline") or "").strip()
        url = (row.get("url") or "").strip()
        if not headline or not url:
            continue
        ts = row.get("datetime")
        publisher = row.get("source") or ""
        items.append(
            RawItem(
                source_id=info.id,
                source_name=f"{info.name} / {publisher}" if publisher else info.name,
                title=headline,
                url=url,
                summary=row.get("summary") or "",
                published_at=datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else None,
                external_id=str(news_id) if news_id is not None else None,
                official=info.official,
                weight=info.weight,
            )
        )
    return items, max_id


class FinnhubSource:
    def __init__(self, info: SourceInfo, api_key: str, category: str):
        self.info = info
        self._api_key = api_key
        self._category = category

    async def fetch(self, client: httpx.AsyncClient, state: SourceState) -> FetchResult:
        params: dict[str, str] = {"category": self._category}
        if state.cursor:
            params["minId"] = state.cursor
        # The key travels in a header so it never shows up in URLs or logs.
        response = await client.get(API_URL, params=params, headers={"X-Finnhub-Token": self._api_key})
        response.raise_for_status()
        items, max_id = parse_news(self.info, response.json())
        cursor = str(max_id) if max_id is not None else state.cursor
        return FetchResult(items=items, state=SourceState(cursor=cursor))


@register("finnhub")
def _factory(info: SourceInfo, entry: dict[str, Any], settings: Settings) -> FinnhubSource | None:
    if not settings.finnhub_api_key:
        return None
    return FinnhubSource(info, settings.finnhub_api_key, entry.get("category", "general"))
