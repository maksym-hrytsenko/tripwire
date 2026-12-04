"""Usage log (monitoring/usage.py): one JSON line per paid call, same format in every project."""

import json
from types import SimpleNamespace

import pytest

from conftest import run
from test_ai import FakeClient, assessor, inputs
from tripwire.monitoring import usage as usage_log
from tripwire.pipeline.ai import estimate_cost

FIELDS = {"v", "ts", "project", "feature", "provider", "model", "input_tokens", "output_tokens",
          "cache_read_tokens", "cache_write_tokens", "chars", "cost_usd"}


@pytest.fixture
def log_file(tmp_path):
    path = tmp_path / "data" / "usage.jsonl"
    usage_log.configure(path)
    yield path
    usage_log.configure(None)


def lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_record_writes_one_line_in_shared_format(log_file):
    usage = SimpleNamespace(input_tokens=812, output_tokens=95, cache_read_input_tokens=300,
                            cache_creation_input_tokens=0)
    usage_log.record("assess", model="claude-haiku-5-5", usage=usage, cost_usd=0.0001295)
    [entry] = lines(log_file)
    assert set(entry) == FIELDS
    assert entry["v"] == 1 and entry["project"] == "tripwire" and entry["provider"] == "anthropic"
    assert (entry["input_tokens"], entry["output_tokens"], entry["cache_read_tokens"]) == (812, 95, 300)
    assert entry["cost_usd"] == pytest.approx(0.0001295)
    assert entry["ts"].endswith("Z")


def test_off_by_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    usage_log.configure(None)
    usage_log.record("assess", model="claude-haiku-5-5")
    assert not list(tmp_path.rglob("*.jsonl"))


def test_write_failure_does_not_raise(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    usage_log.configure(blocker / "usage.jsonl")  # parent is a file: mkdir fails
    try:
        usage_log.record("assess", model="claude-haiku-5-5")
    finally:
        usage_log.configure(None)


def test_assess_call_is_logged_with_its_cost(log_file, db, rules, prefs):
    client = FakeClient()
    ai = assessor(db, rules, client, model="claude-haiku-5-5")
    item, rule = inputs(rules, prefs)
    assert run(ai.assess(item, rule, prefs)) is not None
    run(ai.assess(item, rule, prefs))  # cached: no second line
    [entry] = lines(log_file)
    assert entry["feature"] == "assess" and entry["model"] == "claude-haiku-5-5"
    assert entry["input_tokens"] == 1500 and entry["output_tokens"] == 400
    assert entry["cost_usd"] == pytest.approx(estimate_cost("claude-haiku-5-5", client.messages.resp.usage))


def test_summarize_period_and_features(log_file):
    from datetime import datetime, timedelta, timezone

    usage = SimpleNamespace(input_tokens=100, output_tokens=10, cache_read_input_tokens=5,
                            cache_creation_input_tokens=0)
    usage_log.record("assess", model="claude-haiku-5-5", usage=usage, cost_usd=0.5)
    usage_log.record("translate", model="claude-haiku-5-5", usage=usage, cost_usd=0.25)
    with log_file.open("a") as fh:
        fh.write("not json\n")
    now = datetime.now(timezone.utc)
    s = usage_log.summarize(log_file, now - timedelta(days=7))
    assert (s.total.calls, s.total.input_tokens, s.total.output_tokens, s.total.cache_tokens) == (2, 200, 20, 10)
    assert s.total.cost_usd == pytest.approx(0.75) and set(s.by_feature) == {"assess", "translate"}
    assert usage_log.summarize(log_file, now + timedelta(minutes=1)).total.calls == 0
    assert usage_log.summarize(None, now).total.calls == 0
