"""Translation of a stored news item on request (button «Переклад»).

Brief mode: headline and the feed's text. Full mode: the article page is fetched and its paragraphs
translated (many sites are paywalled; then the bot says so and offers the brief version). Every
answer is cached in `ai_cache` and counts toward the same daily AI budget as the importance stage.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
from datetime import datetime, timezone
from importlib import resources
from typing import Any

import anthropic
import httpx

from ..monitoring import usage as usage_log
from ..pipeline.ai import FALLBACK_BETA, FALLBACK_MODELS, estimate_cost
from ..storage.db import Database

log = logging.getLogger(__name__)

LANGUAGES = {"uk": "Ukrainian", "en": "English", "cs": "Czech", "ru": "Russian", "de": "German", "pl": "Polish"}
MAX_ARTICLE_CHARS = 8000
_P_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


class TranslationUnavailable(RuntimeError):
    """Shown to the user as is (no key, budget spent, model refused)."""


def extract_article(page: str) -> str:
    paragraphs = []
    for raw in _P_RE.findall(page):
        text = html.unescape(_TAG_RE.sub(" ", raw))
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) >= 40:  # skips menus, captions, cookie notes
            paragraphs.append(text)
    return "\n\n".join(paragraphs)[:MAX_ARTICLE_CHARS]


class Translator:
    def __init__(self, client: Any, db: Database, *, model: str, daily_budget_usd: float,
                 http: httpx.AsyncClient | None = None):
        self._client = client
        self._db = db
        self.model = model
        self.daily_budget_usd = daily_budget_usd
        self._http = http

    @classmethod
    def create(cls, api_key: str, db: Database, **kwargs: Any) -> "Translator":
        return cls(anthropic.AsyncAnthropic(api_key=api_key, max_retries=2, timeout=90.0), db, **kwargs)

    def build_request(self, title: str, text: str, lang: str, *, full: bool) -> dict[str, Any]:
        system = resources.files("tripwire.prompts").joinpath("translate.md").read_text(encoding="utf-8")
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 4096 if full else 1024,
            "system": system.replace("{language}", LANGUAGES.get(lang, "Ukrainian")),
            "messages": [{"role": "user", "content": f"Headline: {title}\n\nText:\n{text}".strip()}],
            "output_config": {"effort": "low"},
        }
        if self.model in FALLBACK_MODELS:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        return request

    def _key(self, item_id: str, lang: str, full: bool, text: str) -> str:
        basis = "\x1f".join(["translate", self.model, lang, "full" if full else "brief", item_id, text])
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()

    async def article_text(self, url: str) -> str:
        if self._http is None or not url.startswith("http"):
            return ""
        try:
            response = await self._http.get(url, timeout=20)
            if response.status_code != 200 or "html" not in response.headers.get("content-type", ""):
                return ""
            return extract_article(response.text)
        except httpx.HTTPError:
            return ""

    async def translate(self, item_id: str, title: str, text: str, lang: str, *, full: bool = False) -> str:
        key = self._key(item_id, lang, full, text)
        cached = self._db.ai_cache_get(key)
        if cached is not None:
            return cached["text"]
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._db.ai_spend_today(day) >= self.daily_budget_usd:
            raise TranslationUnavailable("денний бюджет ШІ вичерпано, спробуйте завтра")
        request = self.build_request(title, text, lang, full=full)
        try:
            if "betas" in request:
                response = await self._client.beta.messages.create(**request)
            else:
                response = await self._client.messages.create(**request)
        except Exception as exc:
            log.warning("translation failed", extra={"error": type(exc).__name__})
            raise TranslationUnavailable("сервіс перекладу зараз недоступний") from None
        cost = estimate_cost(self.model, getattr(response, "usage", None))
        self._db.ai_spend_add(day, cost)
        usage_log.record("translate_full" if full else "translate", model=self.model,
                         usage=getattr(response, "usage", None), cost_usd=cost)
        if getattr(response, "stop_reason", None) == "refusal":
            raise TranslationUnavailable("модель відмовилась перекладати цей текст")
        out = "".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text").strip()
        if not out:
            raise TranslationUnavailable("порожня відповідь моделі")
        self._db.ai_cache_put(key, {"text": out})
        return out
