"""Normalization, deduplication and rule scoring."""

from datetime import timedelta

import pytest

from conftest import raw
from tripwire.models import Severity
from tripwire.pipeline.dedup import Deduplicator, DedupKind
from tripwire.pipeline.normalize import canonical_url, clean_text, normalize, title_tokens
from tripwire.pipeline.rules import RuleScorer
from tripwire.sources.simulator import load_scenarios


def test_clean_text_strips_html_and_entities():
    assert clean_text("<p>Rates &amp; <b>yields</b>\n rise</p>") == "Rates & yields rise"


def test_canonical_url_drops_tracking_and_fragment():
    url = "HTTPS://Example.com/a/b/?utm_source=rss&id=5&fbclid=x#top"
    assert canonical_url(url) == "https://example.com/a/b?id=5"


def test_normalize_trims_repeated_title_and_sets_id():
    item = normalize(raw("Fed cuts rates", "Fed cuts rates. The Fed lowered rates by 50bp.", url="https://x.com/a?utm_medium=1"))
    assert item.summary.startswith("The Fed lowered")
    assert item.id == normalize(raw("other", url="https://x.com/a")).id


def test_title_tokens_ignore_stopwords_and_stem():
    assert title_tokens("The tariffs on imports are rising") == {"tariff", "import", "ris"}
    assert title_tokens("U.S. imposes tariffs on European Union") == title_tokens("USA imposing tariff on EU")


def test_dedup_exact_and_same_event():
    dedup = Deduplicator()
    first = normalize(raw("White House imposes 25% tariff on all EU imports", source="wh"))
    rewrite = normalize(raw("Trump imposes 25% tariff on all EU imports effective immediately", source="cnbc"))
    unrelated = normalize(raw("ECB keeps interest rates unchanged", source="ecb"))

    assert dedup.check(first).kind is DedupKind.NEW
    again = dedup.check(first)
    assert again.kind is DedupKind.EXACT
    same = dedup.check(rewrite)
    assert same.kind is DedupKind.SAME_EVENT
    assert same.cluster_id == first.id
    assert same.cluster_sources == {"wh", "cnbc"}
    assert dedup.check(unrelated).kind is DedupKind.NEW


def test_dedup_window_expires():
    dedup = Deduplicator(window=timedelta(hours=1))
    first = normalize(raw("Bank of Japan raises rates to highest since 2008"))
    dedup.check(first)
    later = normalize(raw("Bank of Japan raises rates to highest level since 2008", source="other"))
    later.fetched_at = first.fetched_at + timedelta(hours=2)
    assert dedup.check(later).kind is DedupKind.NEW


@pytest.mark.parametrize("scenario", load_scenarios(), ids=lambda s: s.item.external_id)
def test_rules_match_scenario_expectations(scenario, rules, prefs):
    if scenario.item.external_id.startswith("sim-pf-"):
        pytest.skip("portfolio scenario: needs the portfolio matcher (tests/test_portfolio.py, make simulate)")
    if scenario.expect == "duplicate":
        pytest.skip("handled by deduplication")
    result = RuleScorer(rules).score(normalize(scenario.item), prefs)
    severity = prefs.severity_for(result.score)
    if scenario.item.external_id.startswith("sim-crypto-"):
        pytest.skip("crypto scenario: decided by the crypto classifier (tests/test_urgent.py, make simulate)")
    if scenario.expect in ("urgent", "important"):
        # The general rules only sort the archive; "urgent" scenarios are pushed by the crypto classifier.
        assert severity >= Severity.IMPORTANT, result.reasons
    else:
        assert severity < Severity.IMPORTANT, result.reasons


def test_noise_is_penalized(rules, prefs):
    scorer = RuleScorer(rules)
    news = scorer.score(normalize(raw("US imposes new tariffs on Chinese electric vehicles")), prefs)
    opinion = scorer.score(normalize(raw("Opinion: what new tariffs mean for your portfolio")), prefs)
    assert news.score > opinion.score + 30


def test_profile_hits_raise_score(rules, prefs):
    scorer = RuleScorer(rules)
    item = normalize(raw("Central bank raises key rate", "The hryvnia weakened after the decision."))
    with_profile = scorer.score(item, prefs)
    prefs.keywords, prefs.assets, prefs.regions = [], [], []
    without = scorer.score(item, prefs)
    assert with_profile.score > without.score
    assert "hryvnia" in with_profile.profile_hits


def test_corroboration_raises_score(rules, prefs):
    scorer = RuleScorer(rules)
    item = normalize(raw("Treasury announces sanctions on shipping companies"))
    assert scorer.score(item, prefs, extra_sources=2).score > scorer.score(item, prefs).score


def test_irrelevant_news_scores_zero(rules, prefs):
    result = RuleScorer(rules).score(normalize(raw("Local bakery wins best croissant award")), prefs)
    assert result.score == 0
    assert result.topics == []
