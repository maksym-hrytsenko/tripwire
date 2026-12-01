"""Source parsers, source configuration, settings and log redaction."""

import io
import logging

import httpx
import pytest

from conftest import FIXTURES, ROOT, run
from tripwire.config import ConfigError, load_dotenv, load_settings
from tripwire.monitoring.logging import JsonFormatter, RedactFilter
from tripwire.preferences import Preferences
from tripwire.sources.base import SourceConfigError, SourceInfo, SourceState, build_sources, load_source_configs
from tripwire.sources.finnhub import FinnhubSource, parse_news
from tripwire.sources.rss import RssSource, parse_feed
from tripwire.sources.telegram_web import parse_channel_page

INFO = SourceInfo("fed_press", "Federal Reserve", "rss", 30, official=True, weight=1.4)


def test_rss_parse():
    items = parse_feed(INFO, (FIXTURES / "feed.xml").read_bytes())
    assert len(items) == 2
    assert items[0].title == "Federal Reserve issues FOMC statement"
    assert items[0].published_at.isoformat() == "2026-12-09T19:00:00+00:00"
    assert items[0].official and items[0].weight == 1.4
    assert parse_feed(INFO, (FIXTURES / "feed.xml").read_bytes(), trust_dates=False)[0].published_at is None


def test_rss_conditional_get():
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(304)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await RssSource(INFO, "https://feed.test/rss").fetch(client, SourceState(etag='"abc"', last_modified="Tue"))

    result = run(go())
    assert result.not_modified and result.items == []
    assert seen["if-none-match"] == '"abc"' and seen["if-modified-since"] == "Tue"


def test_rss_retries_a_stray_cdn_error_once():
    calls = []

    def flaky(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(404)
        return httpx.Response(200, content=(FIXTURES / "feed.xml").read_bytes())

    def gone(request):
        calls.append(str(request.url))
        return httpx.Response(404)

    async def go(handler):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await RssSource(INFO, "https://feed.test/rss", retry_delay=0).fetch(client, SourceState())

    assert len(run(go(flaky)).items) == 2
    assert calls[1].startswith("https://feed.test/rss?_=")  # past the edge cache
    calls.clear()
    with pytest.raises(httpx.HTTPStatusError):
        run(go(gone))
    assert len(calls) == 2  # one retry, no more


def test_finnhub_parse_and_cursor():
    payload = [
        {"id": 7, "datetime": 1764000000, "headline": "Stocks fall", "url": "https://n.com/1", "source": "Reuters", "summary": "s"},
        {"id": 9, "datetime": 1764000100, "headline": "Oil jumps", "url": "https://n.com/2", "source": "", "summary": ""},
        {"id": 10, "headline": "", "url": "https://n.com/3"},
    ]
    info = SourceInfo("finnhub_general", "Finnhub", "finnhub", 30)
    items, max_id = parse_news(info, payload)
    assert [i.title for i in items] == ["Stocks fall", "Oil jumps"]
    assert items[0].source_name == "Finnhub / Reuters"
    assert max_id == 10

    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["token"] = request.headers.get("x-finnhub-token")
        return httpx.Response(200, json=payload)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await FinnhubSource(info, "k3y-not-real", "general").fetch(client, SourceState(cursor="5"))

    result = run(go())
    assert result.state.cursor == "10"
    assert "minId=5" in seen["url"] and "k3y" not in seen["url"] and seen["token"] == "k3y-not-real"


def test_telegram_web_parse():
    info = SourceInfo("tg_news", "Telegram: news", "telegram_web", 30)
    items = parse_channel_page(info, (FIXTURES / "telegram_channel.html").read_text())
    assert len(items) == 1  # the photo-only post has no text
    item = items[0]
    assert item.title == "BREAKING: US to impose 50% tariffs on EU steel"
    assert "Effective Monday" in item.summary
    assert item.url == "https://t.me/newsdesk/101"
    assert item.published_at.isoformat() == "2026-11-24T10:00:12+00:00"


def test_channel_post_decorations_are_removed():
    from tripwire.sources.telegram_web import clean_post_line

    assert clean_post_line("❗ US prepares to raise tariffs on China - WSJ|FJ") == "US prepares to raise tariffs on China - WSJ"
    assert clean_post_line("🇺🇦 НБУ зберіг облікову ставку") == "НБУ зберіг облікову ставку"
    assert clean_post_line("$BTC falls 5%") == "$BTC falls 5%"


def test_repository_sources_file_is_valid():
    configs = load_source_configs(ROOT / "config" / "sources.toml")
    ids = [info.id for info, _ in configs]
    assert len(ids) == len(set(ids)) >= 15
    settings = load_settings({}, require_telegram=False)
    sources, warnings = build_sources(ROOT / "config" / "sources.toml", settings)
    assert not warnings
    active = {s.info.id for s in sources}
    # Selective default set: rare, market-moving posters, plus crypto feeds for the urgent filter.
    assert active == {
        "whitehouse_actions", "fed_press", "ofac", "ustr", "sec_press", "ecb_press", "mw_bulletins", "tg_nbu",
        "tg_financialjuice", "coindesk", "theblock", "cointelegraph", "tg_wublockchain",
    }


def test_bad_source_config(tmp_path):
    path = tmp_path / "s.toml"
    path.write_text('[[source]]\nid = "a"\nkind = "rss"\nurl = "x"\ninterval = 2\n')
    with pytest.raises(SourceConfigError):
        load_source_configs(path)


def test_settings_require_telegram():
    with pytest.raises(ConfigError):
        load_settings({})
    s = load_settings({"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_OWNER_ID": "5", "ANTHROPIC_API_KEY": ""})
    assert s.owner_id == 5 and s.llm_model == "claude-haiku-5-5" and s.ai_input == "headline" and not s.ai_available
    with pytest.raises(ConfigError):
        load_settings({"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_OWNER_ID": "x"})


def test_dotenv_does_not_override(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text('# comment\nA=1\nexport B="two"\nC=3\n')
    environ = {"C": "kept"}
    load_dotenv(env_file, environ)
    assert environ == {"A": "1", "B": "two", "C": "kept"}


def test_example_files_contain_no_secrets():
    example = (ROOT / ".env.example").read_text()
    for line in example.splitlines():
        if line.startswith(("TELEGRAM_BOT_TOKEN=", "ANTHROPIC_API_KEY=", "FINNHUB_API_KEY=")):
            assert line.split("=", 1)[1].strip() == ""
    Preferences.from_profile_file(ROOT / "config" / "profile.example.toml").validate()


def test_logs_redact_secrets():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactFilter(["123456:SECRET-token"]))
    logger = logging.getLogger("redact-test")
    logger.addHandler(handler)
    logger.propagate = False
    logger.warning("url https://api.telegram.org/bot123456:SECRET-token/getMe", extra={"url": "bot123456:SECRET-token"})
    out = stream.getvalue()
    assert "SECRET" not in out and "***" in out
