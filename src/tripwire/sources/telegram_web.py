"""Public Telegram channels via the web preview (https://t.me/s/<channel>): no account, no API key."""

from __future__ import annotations

import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

import httpx

from ..config import Settings
from ..models import RawItem
from .base import FetchResult, SourceInfo, SourceState, register


class _ChannelParser(HTMLParser):
    """Collects (post id, datetime, text) from the t.me/s page markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[dict[str, Any]] = []
        self._current: dict[str, Any] | None = None
        self._text_depth = 0
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if tag == "div" and "tgme_widget_message" in classes and attr.get("data-post"):
            self._current = {"post": attr["data-post"], "text": [], "time": None}
            self.posts.append(self._current)
        if self._current is None:
            return
        if tag == "div":
            self._depth += 1
            if "tgme_widget_message_text" in classes and self._text_depth == 0:
                self._text_depth = self._depth
        if tag == "br" and self._text_depth:
            self._current["text"].append("\n")
        if tag == "time" and attr.get("datetime") and self._current["time"] is None:
            self._current["time"] = attr["datetime"]

    def handle_endtag(self, tag: str) -> None:
        if self._current is None or tag != "div":
            return
        if self._text_depth and self._depth == self._text_depth:
            self._text_depth = 0
        self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._current is not None and self._text_depth:
            self._current["text"].append(data)


_TRAILING_TAG = re.compile(r"\s*\|\s*[A-Za-z]{1,4}\s*$")
_LEADING_MARKS = re.compile(r"^[^\w$€£(\"'«]+")


def clean_post_line(line: str) -> str:
    """Drops channel decorations: leading emoji/markers and trailing source tags such as '|FJ'."""
    return _LEADING_MARKS.sub("", _TRAILING_TAG.sub("", line)).strip()


def parse_channel_page(info: SourceInfo, html: str) -> list[RawItem]:
    parser = _ChannelParser()
    parser.feed(html)
    items: list[RawItem] = []
    for post in parser.posts:
        text = "\n".join(clean_post_line(line) for line in "".join(post["text"]).strip().splitlines()).strip()
        if not text:
            continue
        first_line = text.splitlines()[0].strip()
        title = first_line if len(first_line) <= 160 else first_line[:157].rstrip() + "…"
        published = None
        if post["time"]:
            try:
                published = datetime.fromisoformat(post["time"])
            except ValueError:
                published = None
        items.append(
            RawItem(
                source_id=info.id,
                source_name=info.name,
                title=title,
                url=f"https://t.me/{post['post']}",
                summary=text,
                published_at=published,
                external_id=post["post"],
                official=info.official,
                weight=info.weight,
            )
        )
    return items


class TelegramWebSource:
    def __init__(self, info: SourceInfo, channel: str):
        self.info = info
        self.url = f"https://t.me/s/{channel.lstrip('@')}"

    async def fetch(self, client: httpx.AsyncClient, state: SourceState) -> FetchResult:
        response = await client.get(self.url)
        response.raise_for_status()
        return FetchResult(items=parse_channel_page(self.info, response.text), state=state)


@register("telegram_web")
def _factory(info: SourceInfo, entry: dict[str, Any], settings: Settings) -> TelegramWebSource:
    return TelegramWebSource(info, entry["channel"])
