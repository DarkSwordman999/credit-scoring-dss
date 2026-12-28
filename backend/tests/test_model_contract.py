"""Deterministic generated properties and fixed scoring fixtures, not banking quality evidence."""
import random

import pytest

from creditdss.scoring import engine, scorecard, stopfactors
from test_scoring import dossier, SF, MATRIX, DEFAULT_CLASSES


def fixed_dossier(**changes):
    d = dossier(**changes)
    d["as_of"] = "2026-01-01"
    d["client"]["birth_date"] = "1986-01-01"
    return d


def evaluate(d, rules=SF):
    return engine.evaluate(d, scorecard.default_params(), rules, DEFAULT_CLASSES, MATRIX)


def test_golden_expert_card():
    r = evaluate(fixed_dossier())
    assert {k: r[k] for k in (
        "pd", "score", "risk_class", "pdn", "recommendation",
        "rec_amount", "rec_term", "rec_rate", "stop_factors"
    )} == {"pd": .00091, "score": 689.0, "risk_class": "A", "pdn": .2113,
           "recommendation": "approve", "rec_amount": 300000.0, "rec_term": 36,
           "rec_rate": 19.9, "stop_factors": []}
    assert [f["feature"] for f in r["factors"]] == [
        "salary_project", "max_dpd", "pdn", "experience_months", "income", "dpd30_12m"
    ]


def test_income_monotonicity_on_eligible_fixed_contract():
    # Keep salary project disabled, all other dossier data constant, and PDN <= 0.8.
    # This property is specific to the default expert scorecard, not every ML model.
    rnd = random.Random(42)
    values = [30000, 49999, 50000, 99999, 100000] + [rnd.randint(30000, 300000) for _ in range(150)]
    previous = None
    for income in sorted(values):
        r = evaluate(fixed_dossier(employment={"income_confirmed": income}))
        assert r["pd"] is not None, r["stop_factors"]
        if previous is not None:
            assert r["pd"] <= previous["pd"]
            assert r["score"] >= previous["score"]
            assert r["pdn"] <= previous["pdn"]
        previous = r


def test_pd_order_on_generated_scores():
    rng = random.Random(42)
    params = scorecard.default_params()
    for _ in range(400):
        a, b = sorted((rng.randint(295, 719), rng.randint(295, 719)))
        assert 0 < scorecard.pd_from_score(params, b) <= scorecard.pd_from_score(params, a) < 1


@pytest.mark.parametrize("changes, code", [
    ({"client": {"citizenship": "fixture"}}, "SF03"),
    ({"report": {"current_dpd": 1}}, "SF04"),
    ({"report": {"bankruptcy": True}}, "SF05"),
    ({"checks": {"passport": False}}, "SF06"),
    ({"checks": {"stoplist": False}}, "SF07"),
    ({"checks": {"rosfin": False}}, "SF08"),
    ({"application": {"amount": 3000000, "term_months": 12}}, "SF09"),
    ({"report": {"inquiries_6m": 11}}, "SF10"),
    ({"employment": {"income_confirmed": 14000}}, "SF11"),
    ({"employment": {"employment_type": "unemployed"}}, "SF12"),
])
def test_stop_factor_priority_before_score(monkeypatch, changes, code):
    def should_not_score(*args):
        pytest.fail("A stop-factor must short-circuit scoring")
    monkeypatch.setattr(scorecard, "score", should_not_score)
    r = evaluate(fixed_dossier(**changes))
    assert code in [s["code"] for s in r["stop_factors"]]
    assert r["pd"] is None and r["score"] is None and r["recommendation"] == "reject"
    assert r["rec_amount"] is r["rec_rate"] is r["rec_term"] is None


def test_age_and_default_disabled_stop_factor(monkeypatch):
    d = fixed_dossier()
    d["client"]["birth_date"] = "2006-01-02"
    assert "SF01" in [s["code"] for s in evaluate(d)["stop_factors"]]
    d["client"]["birth_date"] = "1957-01-01"
    assert "SF02" in [s["code"] for s in evaluate(d)["stop_factors"]]
    d = fixed_dossier(report={"max_dpd": 90})
    assert "SF13" not in [s["code"] for s in evaluate(d)["stop_factors"]]
    enabled = [{**s, "active": True} for s in SF]
    assert "SF13" in [s["code"] for s in evaluate(d, enabled)["stop_factors"]]
