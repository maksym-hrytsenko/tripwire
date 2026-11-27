"""AI stage: request formation, response parsing, cache and budget. No real API calls."""

import json
from types import SimpleNamespace

from conftest import raw, run
from tripwire.pipeline.ai import AiAssessor, estimate_cost, parse_response
from tripwire.pipeline.normalize import normalize
from tripwire.pipeline.rules import RuleScorer

PAYLOAD = {
    "importance": 88,
    "severity": "urgent",
    "headline": "США запровадили мита 25% на імпорт з ЄС",
    "summary": "Президент підписав прокламацію. Мита діють негайно.",
    "topics": ["tariffs_trade"],
    "affects": {"markets": ["Акції ЄС"], "currencies": ["EUR"], "sectors": [], "assets": []},
    "profile_impact": "Можливе послаблення EUR.",
}


def response(payload=PAYLOAD, stop="end_turn"):
    return SimpleNamespace(
        stop_reason=stop,
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=json.dumps(payload))],
        usage=SimpleNamespace(input_tokens=1500, output_tokens=400, cache_read_input_tokens=0, cache_creation_input_tokens=0),
    )


class FakeMessages:
    def __init__(self, resp):
        self.resp = resp
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.resp


class FakeClient:
    def __init__(self, resp=None):
        self.messages = FakeMessages(resp or response())
        self.beta = SimpleNamespace(messages=FakeMessages(resp or response()))


def assessor(db, rules, client, model="claude-opus-5-5", budget=1.0):
    return AiAssessor(client, db, model=model, effort="low", daily_budget_usd=budget, topic_ids=list(rules.topics))


def inputs(rules, prefs):
    item = normalize(raw("White House imposes 25% tariff on EU imports", "Effective immediately.", official=True))
    return item, RuleScorer(rules).score(item, prefs)


def test_request_shape_opus(db, rules, prefs):
    item, rule = inputs(rules, prefs)
    req = assessor(db, rules, FakeClient()).build_request(item, rule, prefs, 2)
    assert req["model"] == "claude-opus-5-5"
    for forbidden in ("temperature", "top_p", "top_k", "thinking"):
        assert forbidden not in req
    assert req["output_config"]["effort"] == "low"
    schema = req["output_config"]["format"]["schema"]
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(PAYLOAD)
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Ukrainian" in req["system"][0]["text"]
    assert "UAH" in req["system"][0]["text"]  # profile is part of the stable prefix
    assert "Reported by 2 sources" in req["messages"][0]["content"]
    assert req["betas"] == ["server-side-fallback-2026-07-01"] and req["fallbacks"] == "default"


def test_request_shape_haiku_has_no_fallbacks(db, rules, prefs):
    item, rule = inputs(rules, prefs)
    req = assessor(db, rules, FakeClient(), model="claude-haiku-5-5").build_request(item, rule, prefs, 1)
    assert "fallbacks" not in req and "betas" not in req


def test_english_language(db, rules, prefs):
    prefs.lang = "en"
    item, rule = inputs(rules, prefs)
    req = assessor(db, rules, FakeClient()).build_request(item, rule, prefs, 1)
    assert "in English" in req["system"][0]["text"]


def test_assess_parses_caches_and_tracks_spend(db, rules, prefs):
    client = FakeClient()
    ai = assessor(db, rules, client)
    item, rule = inputs(rules, prefs)
    result = run(ai.assess(item, rule, prefs))
    assert result.importance == 88 and result.severity == "urgent"
    assert result.affects.currencies == ["EUR"]
    assert len(client.beta.messages.requests) == 1
    again = run(ai.assess(item, rule, prefs))
    assert again.cached and len(client.beta.messages.requests) == 1
    assert ai.budget_left() < 1.0


def test_haiku_uses_plain_endpoint(db, rules, prefs):
    client = FakeClient()
    item, rule = inputs(rules, prefs)
    run(assessor(db, rules, client, model="claude-haiku-5-5").assess(item, rule, prefs))
    assert len(client.messages.requests) == 1 and not client.beta.messages.requests


def test_budget_exhausted_skips_call(db, rules, prefs):
    client = FakeClient()
    item, rule = inputs(rules, prefs)
    assert run(assessor(db, rules, client, budget=0).assess(item, rule, prefs)) is None
    assert not client.beta.messages.requests


def test_refusal_and_bad_json_return_none():
    assert parse_response(response(stop="refusal")) is None
    bad = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="not json")])
    assert parse_response(bad) is None


def test_cost_estimate():
    usage = SimpleNamespace(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    assert estimate_cost("claude-opus-5-5", usage) == 24.0
    assert estimate_cost("claude-haiku-5-5", usage) == 0.6


def headline_assessor(db, rules, client, model="claude-haiku-5-5"):
    return AiAssessor(
        client, db, model=model, effort="low", daily_budget_usd=1.0, topic_ids=list(rules.topics), headline_only=True
    )


HEADLINE_PAYLOAD = {
    "importance": 86,
    "severity": "urgent",
    "headline": "США запровадили мита 25% на імпорт з ЄС",
    "markets": ["акції ЄС", "акції США", "авто", "зайве"],
    "currencies": ["EUR", "USD"],
}


def test_headline_request_is_small(db, rules, prefs):
    item, rule = inputs(rules, prefs)
    req = headline_assessor(db, rules, FakeClient()).build_request(item, rule, prefs, 3)
    content = req["messages"][0]["content"]
    assert content == "Test (official): White House imposes 25% tariff on EU imports" or content.endswith(
        ": White House imposes 25% tariff on EU imports"
    )
    assert "Effective immediately" not in content and "http" not in content
    assert isinstance(req["system"], str) and len(req["system"]) < 2000
    assert "UAH" in req["system"] and "Ukrainian" in req["system"]
    schema = req["output_config"]["format"]["schema"]
    assert set(schema["required"]) == {"importance", "severity", "headline", "markets", "currencies"}
    assert req["max_tokens"] == 1024
    for forbidden in ("temperature", "top_p", "top_k", "thinking", "betas", "fallbacks"):
        assert forbidden not in req


def test_headline_response_maps_to_affects(db, rules, prefs):
    item, rule = inputs(rules, prefs)
    client = FakeClient(response(HEADLINE_PAYLOAD))
    result = run(headline_assessor(db, rules, client).assess(item, rule, prefs))
    assert result.importance == 86 and result.summary == ""
    assert result.affects.markets == ["акції ЄС", "акції США", "авто"]
    assert result.affects.currencies == ["EUR", "USD"]
    again = run(headline_assessor(db, rules, client).assess(item, rule, prefs))
    assert again.cached and len(client.messages.requests) == 1
