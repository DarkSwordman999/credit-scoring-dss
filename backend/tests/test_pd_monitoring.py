"""Regression fixtures only; no claimed banking validation."""
from datetime import date
from types import SimpleNamespace as NS

from creditdss.services import methodology as m


CLASSES = [["A", 0.1], ["B", None]]


def _records(n, issued, observed, defaults):
    return [(NS(issued_at=issued, outcome_observed_through=observed,
                max_dpd_12m=90 if i < defaults else 0), NS(features={"age": 40}))
            for i in range(n)]


def test_temporal_calibration_has_no_late_outcomes_and_evaluates_holdout():
    params = {"base_points": 500, "base_score": 500, "base_odds": 19,
              "pdo": 20, "characteristics": [{"feature":"age","label":"Возраст","type":"numeric","bins":[{"min":None,"max":None,"points":0,"text":"Техническая фикстура"}]}]}
    history = _records(200, date(2019, 1, 1), date(2020, 1, 1), 40)
    history += _records(200, date(2020, 1, 1), date(2023, 1, 1), 180)
    history += _records(200, date(2022, 1, 1), date(2023, 1, 1), 40)
    result = m.temporal_calibration(params, history, CLASSES)
    assert result["status"] == "evaluated"
    assert result["n_fit"] == result["n_test"] == 200
    assert result["before"]["pd_mean"] == .05
    assert result["after"]["pd_mean"] == .2
    assert result["after"]["brier"] < result["before"]["brier"]
    assert params["base_odds"] == 19  # no implicit deployment


def test_temporal_calibration_does_not_invent_evidence():
    assert m.temporal_calibration({}, [], CLASSES)["status"] == "insufficient_history"
    assert m._calibration_summary([], [], CLASSES)["brier"] is None
    assert not m._calibration_summary([.2], [True], CLASSES)["adequate_sample"]


def test_categorical_override_counts_unknown_recommendation_separately():
    rows = [
        NS(recommendation="reject", outcome="approve", comment="reason"),
        NS(recommendation="approve", outcome="approve", comment=""),
        NS(recommendation="", outcome="reject", comment=""),
    ]
    report = m._decision_summary(rows)
    assert report["n_final"] == 3 and report["n_comparable"] == 2
    assert report["rate"] == .5 and report["n_commented_override"] == 1
    assert report["transitions"] == {"reject → approve": 1}


def test_scoring_card_reports_unvalidated_pd_without_fabricated_interval():
    from creditdss.api.applications import _scoring_out
    sr = NS(id=1, created_at=None, pd=.02, score=500, risk_class="A",
            pdn=.2, stop_factors=[], factors=[], features={}, recommendation="approve",
            rec_amount=None, rec_term=None, rec_rate=None, fallback=False, duration_ms=1, model=None)
    out = _scoring_out(sr)
    assert out["pd_status"] == "bank_calibration_unverified"
    assert out["pd_interval"] is None
