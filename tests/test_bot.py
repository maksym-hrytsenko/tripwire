"""Bot: owner-only access, commands and inline toggles."""

from pathlib import Path

from conftest import ROOT, run
from tripwire.bot.handlers import BotController
from tripwire.bot import texts
from tripwire.monitoring.metrics import Metrics
from tripwire.sources.base import SourceInfo
from tripwire.storage import PreferencesStore

OWNER = 1001


class FakeTelegram:
    def __init__(self):
        self.sent, self.edited, self.answered = [], [], []

    async def send_message(self, chat_id, text, *, silent=False, reply_markup=None, **kw):
        self.sent.append((chat_id, text, reply_markup))

    async def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((chat_id, message_id, text, reply_markup))

    async def answer_callback(self, callback_id, text=""):
        self.answered.append(callback_id)


def controller(db, rules, profile: Path = ROOT / "config" / "profile.example.toml"):
    tg = FakeTelegram()
    bot = BotController(
        telegram=tg, owner_id=OWNER, prefs=PreferencesStore(db, profile), db=db, rules=rules,
        sources=[SourceInfo("fed_press", "Federal Reserve", "rss", 30), SourceInfo("cnbc_top", "CNBC", "rss", 45)],
        metrics=Metrics(), tz="Europe/Kyiv", ai_model=None, ai_budget=2.0,
    )
    return bot, tg


def message(text, user=OWNER, chat_type="private"):
    return {"update_id": 1, "message": {"from": {"id": user}, "chat": {"id": user, "type": chat_type}, "text": text}}


def test_strangers_get_no_reply(db, rules):
    bot, tg = controller(db, rules)
    run(bot.handle_update(message("/start", user=999)))
    run(bot.handle_update(message("/start", chat_type="group")))
    run(bot.handle_update({"update_id": 2, "callback_query": {"id": "c", "from": {"id": 999}, "data": "toggle:pause"}}))
    assert tg.sent == [] and tg.answered == []
    assert bot.prefs.current.paused is False


def test_owner_start_and_help(db, rules):
    bot, tg = controller(db, rules)
    run(bot.handle_update(message("/start")))
    run(bot.handle_update(message("/help@tripwire_bot")))
    assert tg.sent[0][1].startswith(texts.START) and "🏠 Меню" in tg.sent[0][1]
    bottom = tg.sent[0][2]
    labels = [b["text"] for row in bottom["keyboard"] for b in row]
    assert bottom["is_persistent"] and bottom["resize_keyboard"] and "inline_keyboard" not in bottom
    assert {"⚡ Термінові", "📰 Новини", "📊 Реальний вплив", "⚙️ Налаштування"} <= set(labels)
    assert "не дає фінансових порад" in tg.sent[1][1]


def test_thresholds(db, rules):
    bot, _ = controller(db, rules)
    reply = run(bot.handle_command("/thresholds 85 60"))
    assert "85" in reply.text
    assert (bot.prefs.current.urgent_threshold, bot.prefs.current.important_threshold) == (85, 60)
    bad = run(bot.handle_command("/thresholds 50 70"))
    assert bad.text.startswith("⚠️")
    assert bot.prefs.current.urgent_threshold == 85


def test_quiet_commands(db, rules):
    bot, _ = controller(db, rules)
    run(bot.handle_command("/quiet 22:30-7:00"))
    p = bot.prefs.current
    assert (p.quiet_start, p.quiet_end, p.quiet_enabled) == ("22:30", "07:00", True)
    run(bot.handle_command("/quiet urgent hold"))
    assert bot.prefs.current.urgent_in_quiet == "hold"
    run(bot.handle_command("/quiet off"))
    assert bot.prefs.current.quiet_enabled is False
    assert run(bot.handle_command("/quiet 25:00-07:00")).text.startswith("⚠️")


def test_asset_list_commands(db, rules):
    bot, _ = controller(db, rules)
    run(bot.handle_command("/assets add ETH, btc, Tesla"))
    assets = bot.prefs.current.assets
    assert "ETH" in assets and "Tesla" in assets and assets.count("BTC") == 1
    run(bot.handle_command("/assets remove eth"))
    assert "ETH" not in bot.prefs.current.assets


def test_settings_persist_across_restart(db, rules):
    bot, _ = controller(db, rules)
    run(bot.handle_command("/lang en"))
    bot2, _ = controller(db, rules)
    assert bot2.prefs.current.lang == "en"
    run(bot2.handle_command("/reset"))
    assert bot2.prefs.current.lang == "uk"


def test_inline_toggles(db, rules):
    bot, tg = controller(db, rules)
    cb = {"update_id": 3, "callback_query": {"id": "q1", "from": {"id": OWNER}, "data": "topic:crypto",
                                             "message": {"message_id": 7}}}
    run(bot.handle_update(cb))
    assert "crypto" in bot.prefs.current.topics_disabled
    assert tg.answered == ["q1"] and tg.edited[0][1] == 7
    run(bot.handle_update(cb))
    assert "crypto" not in bot.prefs.current.topics_disabled
    bot.handle_callback_data("src:cnbc_top")
    assert bot.prefs.current.sources_disabled == ["cnbc_top"]
    bot.handle_callback_data("src:unknown")
    assert bot.prefs.current.sources_disabled == ["cnbc_top"]
    bot.handle_callback_data("toggle:pause")
    assert bot.prefs.current.paused is True


def test_status_and_unknown(db, rules):
    bot, _ = controller(db, rules)
    status = run(bot.handle_command("/status")).text
    assert "Federal Reserve" in status and "лише правила" in status
    assert run(bot.handle_command("/nope")).text == texts.UNKNOWN
    assert run(bot.handle_command("hello")).text == texts.UNKNOWN


def test_impact_report(db, rules):
    from tripwire.market.assets import AssetCatalog
    from tripwire.market.feedback import MarketFeedback
    from tripwire.market.prices import ProviderRouter
    from tripwire.market.stats import ImpactStats
    from tripwire.market.tracker import ReactionTracker

    bot, tg = controller(db, rules)
    assert "вимкнено" in run(bot.handle_command("/impact")).text
    tracker = ReactionTracker(db, ProviderRouter({}), ["1h"])
    for i in range(6):
        db.execute(
            "INSERT INTO reactions (item_id, event_type, source_id, title, event_time, asset_id, asset_label, provider,"
            " symbol, measure, win, due_at, status, move, sigma, z) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"i{i}", "tariffs_trade", "fed_press", f"Event {i}", f"2026-11-0{i + 1}T15:00:00+00:00", "SPX", "S&P 500",
             "yahoo", "^GSPC", "pct", "1h", "2026-11-01T00:00:00+00:00", "ok", 0.9, 0.3, 3.0 if i % 2 else 0.5),
        )
    bot.market = MarketFeedback(AssetCatalog.load(), tracker, ImpactStats(db, windows=["1h"], ttl_seconds=0))
    text = run(bot.handle_command("/impact")).text
    assert "Виміряно подій: 6, з впливом: 3 (50%)" in text
    assert "Мита й торгівля: 3/6 (50%)" in text
    assert "Federal Reserve: 3/6" in text
    assert "не прогноз" in text
    recent = run(bot.handle_command("/impact recent")).text
    assert "S&amp;P 500 1h: +0.90%, z +3.0 ⚡" in recent


def test_menu_sections_and_command_buttons(db, rules):
    bot, tg = controller(db, rules)
    for section in ("urgent", "news", "report", "portfolio", "tax", "settings", "topics", "sources", "help"):
        reply = bot.handle_callback_data(f"nav:{section}")
        assert reply.text, section
        if section != "report":  # without market feedback the report section is a short note
            assert reply.markup()["inline_keyboard"], section
    run(bot.handle_update({"update_id": 2, "callback_query": {"id": "q", "from": {"id": OWNER},
                                                              "data": "cmd:urgent types", "message": {"message_id": 5}}}))
    assert tg.sent and tg.answered  # the command's answer comes as a new message


def test_bottom_menu_buttons_open_sections(db, rules):
    bot, tg = controller(db, rules)
    run(bot.handle_update(message("📰 Новини")))
    assert "Новини" in tg.sent[-1][1] and "inline_keyboard" in tg.sent[-1][2]
    run(bot.handle_update(message("⚙️ Налаштування")))
    assert "Налаштування" in tg.sent[-1][1]
    run(bot.handle_update(message("якийсь текст")))
    assert "keyboard" in tg.sent[-1][2]  # an unknown text brings the bottom menu back
    reply = run(bot.handle_command("/menu"))
    assert reply.markup()["keyboard"] and "🏠 Меню" in reply.text


def test_news_off_and_on(db, rules):
    bot, tg = controller(db, rules)
    reply = run(bot.handle_command("/news off"))
    assert reply.text == texts.NEWS_OFF and bot.prefs.current.news_enabled is False
    assert "🔕 новини вимкнено" in bot.menu_text()
    assert "🔕 вимкнено" in bot.settings_view().text
    assert run(bot.handle_command("/news on")).text == texts.NEWS_ON and bot.prefs.current.news_enabled
    # the button flips the setting and redraws the screen it was pressed on
    section = bot.handle_callback_data("news:news")
    assert bot.prefs.current.news_enabled is False and section.text == texts.MENU_NEWS
    labels = [b["text"] for row in section.markup()["inline_keyboard"] for b in row]
    assert "🔔 Увімкнути новини" in labels
    assert "Налаштування" in bot.handle_callback_data("news:settings").text and bot.prefs.current.news_enabled
    assert bot.handle_callback_data("news:reply").text == texts.NEWS_OFF


def test_costs_command(db, rules, tmp_path):
    import json
    from datetime import datetime, timedelta, timezone

    from tripwire.monitoring import usage as usage_log

    log = tmp_path / "usage.jsonl"
    now = datetime.now(timezone.utc)
    rows = [("assess_headline", 3, 1000, 100, 0.004), ("translate", 1, 500, 300, 0.002), ("assess_headline", 40, 9, 9, 9)]
    with log.open("w") as fh:
        for feature, days_ago, tin, tout, usd in rows:
            ts = (now - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
            fh.write(json.dumps({"v": 1, "ts": ts, "feature": feature, "input_tokens": tin, "output_tokens": tout,
                                 "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": usd}) + "\n")
    usage_log.configure(log)
    try:
        bot, _ = controller(db, rules)
        text = run(bot.handle_command("/costs")).text
        assert "Запитів: 2" in text and "1 500 на вході · 400 на виході" in text and "≈ $0.006" in text
        assert "• оцінка новин (заголовки): 1 запит, 1 100 токенів, $0.004" in text
        assert "неповним" not in text  # the log is older than the week
        assert "Запитів: 2" in run(bot.handle_command("/costs month")).text
        run(bot.handle_command("/costs weekly off"))
        assert bot.prefs.current.cost_weekly is False
    finally:
        usage_log.configure(None)
    empty = run(bot.handle_command("/costs")).text
    assert "Платних запитів не було" in empty and "неповним" in empty
