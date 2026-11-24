from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tripwire.models import RawItem
from tripwire.pipeline.rules import RuleBook
from tripwire.preferences import Preferences
from tripwire.storage import Database

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run(coro):
    return asyncio.run(coro)


def raw(title: str, summary: str = "", *, source: str = "test", url: str | None = None, official: bool = False,
        weight: float = 1.0, published: datetime | None = None) -> RawItem:
    return RawItem(
        source_id=source,
        source_name=source.title(),
        title=title,
        url=url or f"https://example.com/{abs(hash((title, source)))}",
        summary=summary,
        published_at=published or datetime.now(timezone.utc),
        official=official,
        weight=weight,
    )


@pytest.fixture
def prefs() -> Preferences:
    return Preferences.from_profile_file(ROOT / "config" / "profile.example.toml")


@pytest.fixture(scope="session")
def rules() -> RuleBook:
    return RuleBook.load()


@pytest.fixture
def db():
    database = Database(":memory:")
    yield database
    database.close()
