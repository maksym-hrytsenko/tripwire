"""Urgent filter: rules (level 1), similarity to past movers (level 2), the model check (level 3, fake client),
deduplication and merging without caps, the bot command and the offline timeline."""

from datetime import datetime, timedelta, timezone

from conftest import raw, run
from tripwire.delivery.formatter import format_alert
from tripwire.delivery.notifier import Notifier
from tripwire.models import Severity
from tripwire.pipeline.ai import AiAssessor, UrgentCheck, build_verify_message, verify_schema
from tripwire.pipeline.gate import UrgentGate
from tripwire.pipeline.normalize import normalize, title_tokens
from tripwire.pipeline.pipeline import Pipeline
from tripwire.preferences import Preferences
from tripwire.urgent.filter import SimilaritySettings, UrgentFilter
from tripwire.urgent.similarity import ExemplarIndex, tokens
from tripwire.urgent.simulation import load_steps, simulate

FILTER = UrgentFilter.load()
CLASSIFIER = FILTER.classifier
ASSETS = ["BTC", "ETH", "NVDA"]
HACK = "Bybit exchange hacked: $1.5 billion in ETH stolen from its cold wallet"
TARIFF = "Trump: Impose a tariff of 100% on China - Truth Social"
HUANG = "Nvidia CEO Jensen Huang resigns, CFO Colette Kress named interim CEO"


def classify(text, assets=ASSETS, **kw):
    return CLASSIFIER.classify(text, CLASSIFIER.assets(assets), **kw)


# --- level 1: rules ------------------------------------------------------------------------------------


def test_scopes_decide_which_assets_an_event_moves():
    tariff = classify(TARIFF)
    assert tariff.type.id == "tariff_shock" and tariff.assets == ASSETS and tariff.entity == "china"
    hack = classify(HACK)
    assert hack.type.id == "exchange_hack" and hack.assets == ["ETH", "BTC"] and hack.amount_usd == 1.5e9
    huang = classify(HUANG)
    assert huang.type.id == "leadership_change" and huang.assets == ["NVDA"] and huang.entity == "nvidia"
    chips = classify("US imposes new export controls on AI chips to China")
    assert chips.type.id == "export_controls" and chips.assets == ["NVDA"]  # sector words, no company name
    assert classify(HUANG, ["BTC", "ETH"]) is None  # a company event moves only that company
    assert classify(HACK, ["NVDA"]) is None


def test_modifiers_commentary_breaking_and_speculation():
    assert classify("BREAKING: Trump: Impose a tariff of 100% on China").score >= 80  # BREAKING is not a speaker
    quote = classify("Mexico's President Sheinbaum: US imposes 25% tariffs on all imports from Mexico")
    assert "commentary" in quote.reasons
    assert classify("Trump could impose 50% tariffs on EU goods").score <= 60
    # the first reports of a huge hack at a major exchange are hedged, but still urgent
    hedged = classify("Tether CEO: Tether froze over $1.567 billion USDT linked to possible Binance exchange hack")
    assert hedged.can_be_urgent(75)
    follow = classify("Binance Fully Replenishes Assets Following $6.3B Hack")
    assert not follow.can_be_urgent(75)


def test_unknown_assets_and_kinds():
    sol = CLASSIFIER.assets(["SOL"])[0]
    assert sol.kind == "crypto" and sol.ticker == "SOLUSDT"
    aapl, pepe = CLASSIFIER.assets(["AAPL", "PEPE:crypto"])
    assert (aapl.kind, aapl.provider, aapl.ticker) == ("stock", "yahoo", "AAPL")
    assert (pepe.kind, pepe.provider, pepe.ticker) == ("crypto", "binance", "PEPEUSDT")
    assert classify("Apple CEO Tim Cook steps down", ["AAPL"]) is None  # unknown assets match their symbol only
    assert classify("AAPL CEO steps down, board names interim CEO", ["AAPL"]).assets == ["AAPL"]


# --- level 2: similarity -------------------------------------------------------------------------------


def small_index():
    return ExemplarIndex.from_dict({
        "exemplars": [
            {"title": "Trump: Impose a tariff of 100% on China", "type": "tariff_shock", "group": "crypto", "move": 9.6},
            {"title": "Nvidia CEO Jensen Huang resigns as CEO", "type": "leadership_change", "group": "nvda", "move": 5.3},
        ],
        "idf": {"tariff": 6.0, "china": 3.0, "trump": 2.0, "#%": 1.0, "impose": 4.0, "huang": 8.0, "resigns": 6.0},
        "default_idf": 9.0,
        "stats": {"tariff_shock": {"moves": 12, "median_move": 2.1, "period": "12.2024–11.2026"}},
    })


def test_similarity_bonus_penalty_and_rescue():
    flt = UrgentFilter(CLASSIFIER, small_index(), SimilaritySettings(high=0.5, mid=0.3, low=0.12, bonus_high=10,
                                                                     bonus_mid=5, penalty_unlike=10, rescue=0.6))
    text = "Trump: Impose a tariff of 100% on China"
    close = flt.evaluate(text, text, ASSETS)
    assert close.score == min(100, classify(text).score + 10) and close.exemplar.startswith("Trump: Impose")
    other = "US imposes 25% tariff on Vietnamese furniture"
    assert flt.evaluate(other, other, ASSETS).score == classify(other).score - 10
    # no rule matches, but the wording is very close to a past mover: that mover's type
    rescued = flt.evaluate("Nvidia's Jensen Huang resigns", "Nvidia's Jensen Huang resigns", ASSETS)
    assert rescued is not None and rescued.type.id == "leadership_change" and rescued.assets == ["NVDA"]
    assert "similar" in rescued.reasons[0]


def test_shipped_exemplars_load_and_carry_study_numbers():
    assert len(FILTER.index) > 10 and FILTER.index.idf
    assert any(t.history.moves for t in FILTER.types.values())
    assert "tariff" in tokens("Trump: impose a tariff of 100% on China") and "#%" in tokens("100% tariff")


# --- gate: dedup and merging, no caps --------------------------------------------------------------------


def admit(gate, item_id, key, title, at, event_type="urgent:tariff_shock", assets=("BTC",)):
    return gate.admit(item_id=item_id, key=key, event_type=event_type, coins=list(assets),
                      tokens=title_tokens(title), line=title, now=at, merge_window=timedelta(hours=6))


def test_gate_has_no_daily_cap_or_interval(db):
    gate, t0 = UrgentGate(db), datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    events = [("tariff_shock:canada", "US imposes 25% tariffs on Canada", "urgent:tariff_shock"),
              ("central_bank_emergency:fed", "Fed cuts rates in emergency meeting", "urgent:central_bank_emergency"),
              ("exchange_failure:binance", "Binance halts withdrawals", "urgent:exchange_failure"),
              ("war_major:russia", "Russia declares war", "urgent:war_major"),
              ("leadership_change:nvidia", "Nvidia CEO resigns", "urgent:leadership_change")]
    decisions = [admit(gate, f"i{i}", k, t, t0 + timedelta(minutes=5 * i), e) for i, (k, t, e) in enumerate(events)]
    assert [d.action for d in decisions] == ["push"] * 5  # a crisis: every new event arrives


def test_gate_merges_the_same_event_and_bursts_but_not_days_later(db):
    gate, t0 = UrgentGate(db), datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    assert admit(gate, "a", "tariff_shock:china", "US to apply 34% tariff on imports from China", t0).action == "push"
    same = admit(gate, "b", "tariff_shock:china", "White House confirms 34% China tariff", t0 + timedelta(hours=2))
    assert same.action == "merge"
    burst = admit(gate, "c", "tariff_shock:eu", "US to apply 20% tariff on EU", t0 + timedelta(minutes=10))
    assert burst.action == "merge"  # the country lines of one announcement: one message
    later = admit(gate, "d", "tariff_shock:china", "US raises China tariffs to 125%", t0 + timedelta(days=7))
    assert later.action == "push"  # no repeat block: a new decision about the same country days later
    nvda = ("urgent:leadership_change", ["NVDA"])
    assert admit(gate, "e", "leadership_change:nvidia", "Nvidia CEO resigns", t0, *nvda).action == "push"
    back = admit(gate, "f", "leadership_change:nvidia", "Nvidia reinstates Huang as CEO", t0 + timedelta(days=12), *nvda)
    assert back.action == "push"


# --- pipeline with level 3 -----------------------------------------------------------------------------


class Sender:
    def __init__(self):
        self.sent, self.edited = [], []

    async def send_message(self, chat_id, text, *, silent=False, **kw):
        self.sent.append((text, silent))
        return {"message_id": len(self.sent)}

    async def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((message_id, text))


class FakeVerifier:
    """A stand-in for AiAssessor: no network, records what level 3 was asked."""

    def __init__(self, check):
        self.check, self.calls, self.assess_calls = check, [], 0

    async def verify_urgent(self, item, label, assets, prefs):
        self.calls.append((item.title, label, assets))
        return self.check

    async def assess(self, item, rules, prefs, cluster_sources=1):
        self.assess_calls += 1
        return None


def pipeline(db, rules, prefs, **kw):
    prefs.urgent_event_threshold = 75
    prefs.urgent_assets = list(ASSETS)
    return Pipeline(db, rules, lambda: prefs, urgent=FILTER, **kw)


def test_general_news_are_archived_and_market_events_pushed(db, rules, prefs):
    p = pipeline(db, rules, prefs)
    general = raw("National Bank of Ukraine raises key policy rate to 17%, tightens hryvnia FX rules", source="tg_nbu",
                  official=True, weight=1.3)
    alerts, decisions = run(p.process([general, raw(HACK, source="coindesk"), raw(HUANG, source="fj")]))
    assert decisions[0].outcome == "below_threshold" and decisions[0].severity == Severity.IMPORTANT
    assert [a.channel for a in alerts] == ["market", "market"]
    assert alerts[0].assets == ["ETH", "BTC"] and alerts[1].assets == ["NVDA"] and "Чому терміново" in alerts[1].why
    assert db.query("SELECT event_type FROM items WHERE title = ?", (HACK,))[0][0] == "urgent:exchange_hack"


def test_level3_confirms_with_a_short_version_and_direction(db, rules, prefs):
    check = UrgentCheck(True, "high", {"NVDA": "down"}, "Дженсен Хуанг пішов з посади CEO Nvidia.", "Зміна CEO.")
    ai = FakeVerifier(check)
    alerts, _ = run(pipeline(db, rules, prefs, ai=ai).process([raw(HUANG, source="fj")]))
    assert ai.calls == [(HUANG, "Зміна керівництва компанії", ["NVDA"])] and ai.assess_calls == 0
    alert = alerts[0]
    assert alert.headline == check.summary and alert.direction == {"NVDA": "down"} and alert.impact == "high"
    text = format_alert(alert, rules)
    assert "NVDA ↓" in text and "сильний" in text and "не прогноз" in text


def test_level3_rejects_and_failure_falls_back_to_rules(db, rules, prefs):
    no = UrgentCheck(False, "low", {"BTC": "unclear", "ETH": "unclear", "NVDA": "unclear"}, "", "Підсумок, не подія.")
    alerts, decisions = run(pipeline(db, rules, prefs, ai=FakeVerifier(no)).process([raw(TARIFF, source="fj")]))
    assert alerts == [] and decisions[0].outcome == "ai_rejected" and decisions[0].severity == Severity.IMPORTANT
    alerts, _ = run(pipeline(db, rules, prefs, ai=FakeVerifier(None)).process([raw(HACK, source="coindesk")]))
    assert alerts[0].severity == Severity.URGENT and alerts[0].original_language  # no model answer: rules decide


def test_related_news_edit_the_first_message(db, rules, prefs, monkeypatch):
    monkeypatch.setattr("tripwire.delivery.notifier.MIN_INTERVAL", 0.0)
    prefs.quiet_enabled = False
    p = pipeline(db, rules, prefs)
    sender = Sender()
    notifier = Notifier(sender, 1, rules, lambda: prefs, db)
    alerts, _ = run(p.process([raw(HACK, source="coindesk")]))
    run(notifier.deliver(alerts))
    assert len(sender.sent) == 1 and "🎯 Чому терміново" in sender.sent[0][0]
    rewrite = raw("Bybit exchange hacked, $1.5 billion in ETH stolen from cold wallet", source="theblock")
    related = raw("Bybit CEO confirms hack, says $1.4B in ETH was drained", source="cointelegraph")
    alerts, decisions = run(p.process([rewrite, related]))
    assert [d.outcome for d in decisions] == ["same_event", "merged"]
    run(notifier.deliver(alerts))
    assert len(sender.sent) == 1  # no new notification
    message_id, text = sender.edited[-1]
    assert message_id == 1 and "Також про цю подію" in text and "Cointelegraph" in text and "Theblock" in text


def test_portfolio_push_needs_a_catastrophe_in_a_large_direct_holding(db, rules, prefs):
    from test_portfolio import sample_portfolio
    from tripwire.portfolio.matcher import PortfolioMatcher

    p = pipeline(db, rules, prefs, portfolio=PortfolioMatcher(sample_portfolio))
    alerts, decisions = run(p.process([raw("Apple unexpectedly suspends dividend and withdraws guidance")]))
    assert alerts == [] and decisions[0].severity == Severity.IMPORTANT  # bad, but no catastrophe
    alerts, _ = run(p.process([raw("Apple files for Chapter 11 bankruptcy protection")]))
    assert len(alerts) == 1 and alerts[0].channel == "portfolio" and "катастрофа" in alerts[0].why


def test_verify_request_sends_headline_and_short_excerpt_only(db, prefs):
    ai = AiAssessor(object(), db, model="claude-haiku-5-5", effort="low", daily_budget_usd=0.1, topic_ids=[],
                    headline_only=True)
    long_text = HUANG + ". " + "Background paragraph about the company history. " * 40
    item = normalize(raw(HUANG, long_text, source="fj"))
    request = ai.build_verify_request(item, "Зміна керівництва компанії", ["NVDA"], prefs)
    message = request["messages"][0]["content"]
    assert HUANG in message and len(message) < len(HUANG) + 400 and message.count("Background") < 10
    assert "NVDA" in request["system"] and "Ukrainian" in request["system"]
    assert not {"temperature", "top_p", "top_k"} & set(request)
    assert request["output_config"]["format"]["schema"] == verify_schema(["NVDA"])
    assert build_verify_message(normalize(raw(HUANG, source="fj"))).count(HUANG) == 1


def test_preferences_from_the_previous_version_migrate():
    old = {"crypto_enabled": False, "crypto_coins": ["BTC", "SOL"], "crypto_urgent_threshold": 80,
           "urgent_daily_limit": 2, "urgent_min_interval_minutes": 120}
    p = Preferences.from_dict(old)
    assert p.urgent_enabled is False and p.urgent_assets == ["BTC", "SOL", "ETH", "NVDA"]
    assert not hasattr(p, "urgent_daily_limit")


# --- simulation and bot ----------------------------------------------------------------------------------


def test_simulated_timeline_matches_expectations(prefs):
    results = run(simulate(load_steps(), prefs))
    wrong = [(r.step.title, r.step.expect, r.outcome, r.score) for r in results if not r.ok]
    assert wrong == []
    assert {r.outcome for r in results} == {"push", "merge", "archive"}
    pushes = [r for r in results if r.outcome == "push"]
    assert min(b.at - a.at for a, b in zip(pushes, pushes[1:])) < timedelta(minutes=60)  # no interval


def test_bot_urgent_command(db, rules):
    from test_bot import controller

    bot, _ = controller(db, rules)
    bot.urgent = FILTER
    view = run(bot.handle_command("/urgent")).text
    assert "BTC, ETH, NVDA" in view and "Обмежень кількості немає" in view and "Митний шок" in view
    run(bot.handle_command("/urgent add sol:crypto"))
    assert bot.prefs.current.urgent_assets == ["BTC", "ETH", "NVDA", "SOL:crypto"]
    run(bot.handle_command("/crypto remove BTC"))  # the old command still works
    assert bot.prefs.current.urgent_assets == ["ETH", "NVDA", "SOL:crypto"]
    run(bot.handle_command("/urgent threshold 85"))
    run(bot.handle_command("/urgent ai off"))
    p = bot.prefs.current
    assert (p.urgent_event_threshold, p.urgent_ai_verify) == (85, False)
    assert "⚠️" in run(bot.handle_command("/urgent threshold 500")).text
    check = run(bot.handle_command(f"/urgent check {HUANG}")).text
    assert "Зміна керівництва" in check and "NVDA" in check
    assert "Тип" not in run(bot.handle_command("/urgent check Apple unveils a new iPhone")).text
    assert "🔴" in run(bot.handle_command("/urgent types")).text
    assert "самі вони ніколи не змінюються" in run(bot.handle_command("/thresholds")).text
    help_text = run(bot.handle_command("/help")).text
    assert "митний шок" in help_text and "Без лімітів" in help_text and "{urgent_types}" not in help_text


# --- macro data surprises -------------------------------------------------------------------------------------


def test_macro_print_parsing_and_steps():
    from tripwire.urgent.macro import parse_print, step_of

    p = parse_print("BREAKING: US CPI YOY ACTUAL 3.6% (FORECAST 3.0%, PREVIOUS 2.9%) $MACRO")
    assert (p.key, p.actual, p.forecast, p.previous) == ("US CPI YOY", 3.6, 3.0, 2.9)
    j = parse_print("US INITIAL JOBLESS CLAIMS ACTUAL 189K (FORECAST 200K, PREVIOUS 203K ,REVISION 202K) $MACRO")
    assert (j.actual, j.forecast) == (189_000, 200_000)
    assert parse_print("US NONFARM PAYROLLS ACTUAL 119K (FORECAST -, PREVIOUS 22K)").forecast is None
    assert parse_print("Fed's Barkin: inflation still too high") is None
    assert step_of("3.1%") == 0.1 and step_of("189K") == 1000 and step_of("1.697M") == 1000 and step_of("54") == 1


def test_only_extreme_macro_surprises_are_urgent():
    flt = UrgentFilter.load()
    big = flt.evaluate("US CPI YOY ACTUAL 3.6% (FORECAST 3.0%, PREVIOUS 2.9%) $MACRO",
                       "US CPI YOY ACTUAL 3.6% (FORECAST 3.0%, PREVIOUS 2.9%) $MACRO", ["BTC", "ETH", "NVDA"])
    assert big is not None and big.type.id == "macro_surprise" and big.can_be_urgent(75)
    assert set(big.assets) == {"BTC", "ETH", "NVDA"} and "проти прогнозу 3.0%" in big.surprise
    assert big.key == "macro_surprise:us cpi yoy"
    usual = "US CPI YOY ACTUAL 3.1% (FORECAST 3.0%, PREVIOUS 2.9%) $MACRO"
    small = flt.evaluate(usual, usual, ["BTC", "ETH", "NVDA"])
    assert small is None or not small.can_be_urgent(75)
    other = "GERMAN CPI YOY PRELIM ACTUAL 4.6% (FORECAST 2.7%, PREVIOUS 2.80%) $MACRO"  # not a watched release
    signal = flt.evaluate(other, other, ["BTC"])
    assert signal is None or signal.type.id != "macro_surprise"


# --- level-2 exemplars from live feedback ---------------------------------------------------------------------


def test_learning_proposes_movers_of_urgent_types_and_adds_them(db, rules):
    from datetime import datetime, timezone

    from conftest import run
    from test_bot import controller
    from tripwire.market.tracker import SCHEMA
    from tripwire.urgent import learning

    db.ensure_schema(SCHEMA)
    now = datetime.now(timezone.utc).isoformat()

    def reaction(item, title, asset, z):
        db.execute("INSERT INTO reactions (item_id, event_type, source_id, title, event_time, asset_id, asset_label, "
                   "provider, symbol, measure, win, due_at, status, z, move) VALUES (?, 'markets', 'fj', ?, ?, ?, ?, "
                   "'binance', 'X', 'pct', '1h', ?, 'ok', ?, 2.5)", (item, title, now, asset, asset, now, z))

    reaction("a", "Binance suspends all withdrawals after a $900M exploit", "BTC", -5.2)
    reaction("b", "Bitcoin price analysis: what next for BTC", "BTC", 4.1)  # no urgent type
    reaction("c", "Kraken halts withdrawals, cites insolvency at a lending partner", "ETH", 1.1)  # small move
    flt = UrgentFilter.load()
    found = learning.candidates(db, flt, ["BTC", "ETH", "NVDA"])
    assert [c.item_id for c in found] == ["a"] and found[0].type in ("exchange_hack", "exchange_failure")
    before = len(flt.index)
    learning.add(db, flt, found[0])
    assert len(flt.index) == before + 1 and learning.learned(db)[0]["title"].startswith("Binance suspends")
    assert learning.candidates(db, flt, ["BTC", "ETH"]) == []  # already an exemplar
    fresh = UrgentFilter.load()
    assert learning.attach(db, fresh) == 1 and len(fresh.index) == before + 1  # survives a restart

    bot, _ = controller(db, rules)
    bot.urgent = fresh
    listing = run(bot.handle_command("/urgent learn list"))
    assert "Binance suspends" in listing.text
    removed = run(bot.handle_command("/urgent learn remove 1"))
    assert "Прибрано" in removed.text and learning.learned(db) == [] and len(fresh.index) == before


# --- refutations ----------------------------------------------------------------------------------------------


def test_denial_of_a_pushed_event_becomes_a_reply_once(db, rules, prefs):
    from datetime import datetime, timedelta, timezone

    from conftest import run
    from tripwire.delivery.notifier import Notifier
    from tripwire.models import Affects, Alert, RawItem, Severity
    from tripwire.pipeline.gate import UrgentGate
    from tripwire.pipeline.normalize import normalize

    now = datetime.now(timezone.utc)

    def item(title):
        return normalize(RawItem(source_id="fj", source_name="FinancialJuice", title=title, url="https://t.me/x/1",
                                 published_at=now), now)

    gate = UrgentGate(db)
    hack = item("Binance hacked: $400 million stolen from its hot wallet")
    gate.admit(item_id=hack.id, key="exchange_hack:binance", event_type="urgent:exchange_hack", coins=["BTC"],
               tokens=hack.tokens, line=hack.title, now=now, merge_window=timedelta(hours=6))
    gate.attach_message(hack.id, 77, "🔴 …")
    unrelated = item("Kremlin denies reports of talks with Kyiv")
    assert gate.refuted_by(unrelated.title, unrelated.tokens, now) is None
    plain = item("Binance hot wallet outflows continue")  # no denial
    assert gate.refuted_by(plain.title, plain.tokens, now) is None
    denial = item("Binance denies reports of a hack, says the hot wallet is safe and funds are SAFU")
    record = gate.refuted_by(denial.title, denial.tokens, now + timedelta(minutes=20))
    assert record is not None and record["message_id"] == 77
    assert gate.refuted_by(denial.title, denial.tokens, now + timedelta(minutes=25)) is None  # one reply per push

    sent = []

    class Sender:
        async def send_message(self, chat_id, text, *, silent=False, **kw):
            sent.append((text, kw.get("reply_to"), silent))

    notifier = Notifier(Sender(), 1, rules, lambda: prefs, db)
    run(notifier.deliver([Alert(item=denial, score=0, severity=Severity.URGENT, topics=[], headline=denial.title,
                                summary="", affects=Affects(), refutes=record)]))
    assert sent and sent[0][1] == 77 and "Можливе спростування" in sent[0][0]
