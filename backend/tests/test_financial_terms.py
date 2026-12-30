"""Engineering acceptance examples; inputs are deterministic fixtures, not ML data."""
from types import SimpleNamespace as NS
from decimal import Decimal

import pytest
from creditdss.services import financial_terms as ft


def score(**features):
    f = dict(income=60000, income_confirmed=60000, monthly_payments=10000, amount=300000, term_months=36, rate=18)
    f.update(features)
    return NS(id=42, features=f, recommendation="approve", rec_amount=300000, rec_term=36, rec_rate=18)


def decision(term=12, amount=300000, rate=18, outcome="approve"):
    return NS(outcome=outcome, amount=amount, term_months=term, rate=rate)


def test_36_months_to_12_same_income_and_obligations():
    comp = ft.comparison(score(), decision())
    assert comp["basis_status"] == "available" and comp["income_source"] == "confirmed_income"
    assert comp["income"] == 60000 and comp["existing_monthly_payments"] == 10000
    assert comp["requested"]["monthly_payment"] == 10845.72
    assert comp["requested"]["pdn"] == pytest.approx(.34742864434625)
    assert comp["recommended"] == comp["requested"]
    assert comp["final"]["monthly_payment"] == 27504
    assert comp["final"]["pdn"] == pytest.approx(.62506663119781)
    assert (comp["requested"]["pdn_band"], comp["final"]["pdn_band"]) == ("lt_50", "50_to_80")
    reasons, proposal = ft.proposed_override(score(), "approve", 300000, 12, 18)
    assert reasons == ["term_changed", "pdn_band_changed"] and proposal == comp["final"]


def test_actual_salary_project_income_is_not_replaced_by_confirmed_income():
    comp = ft.comparison(score(income=120000, income_confirmed=60000, salary_avg=120000, salary_project=True), decision())
    assert comp["income"] == 120000 and comp["income_source"] == "abs_salary"
    assert comp["final"]["pdn"] == pytest.approx((10000 + 27503.99787186868)/120000)
    assert comp["requested"]["pdn_band"] == comp["final"]["pdn_band"] == "lt_50"


@pytest.mark.parametrize("income", [None, 0, -1, float("nan"), float("inf"), 1e-300, True])
def test_missing_or_unusable_income_is_not_99_percent_or_zero(income):
    sc = score(income=income)
    comp = ft.comparison(sc, decision())
    assert comp["basis_status"] == "missing_income" and comp["income"] is None
    assert all(comp[k]["pdn"] is None and comp[k]["pdn_band"] is None for k in ("requested", "recommended", "final"))
    assert comp["requested"]["monthly_payment"] == 10845.72
    assert "financial_basis_missing" in ft.proposed_override(sc, "approve", 300000, 36, 18)[0]


def test_missing_obligations_not_silently_zero_or_denied_if_known_zero():
    comp = ft.comparison(score(monthly_payments=None))
    assert comp["basis_status"] == "missing_obligations" and comp["requested"]["pdn"] is None
    c = ft.comparison(score(monthly_payments=0))
    assert c["basis_status"] == "available" and c["requested"]["pdn"] == pytest.approx(10845.718660775/60000)


def test_unlinked_legacy_decision_has_no_fabricated_pdn_on_any_row():
    comp = ft.comparison(score(), decision(), legacy_unlinked=True)
    assert comp["basis_status"] == "unlinked_legacy_decision" and comp["scoring_id"] is None
    assert comp["income"] is comp["existing_monthly_payments"] is None
    assert all(comp[k]["pdn"] is None for k in ("requested", "recommended", "final"))
    assert comp["final"]["monthly_payment"] == 27504


def test_draft_request_payment_without_score_or_numeric_pdn():
    comp = ft.comparison(None, draft_terms=(300000,36,18))
    assert comp["basis_status"] == "no_scoring" and comp["requested"]["monthly_payment"] == 10845.72
    assert comp["requested"]["pdn"] is None and comp["recommended"] is comp["final"] is None


@pytest.mark.parametrize("pdn,band", [("0.4999999999", "lt_50"), ("0.5", "50_to_80"),
                                      ("0.7999999999", "50_to_80"), ("0.8", "ge_80")])
def test_exact_threshold_boundaries(pdn, band):
    assert ft.pdn_band(Decimal(pdn)) == band


def test_old_comment_rules_preserved_and_added_triggers_are_independent():
    sc = score()
    assert ft.proposed_override(sc, "approve", 300000, 36, 18)[0] == []
    assert ft.proposed_override(sc, "reject", None, None, None)[0] == ["outcome_changed"]
    assert "amount_increased" in ft.proposed_override(sc, "approve", 310000, 36, 18)[0]
    assert "rate_decreased" in ft.proposed_override(sc, "approve", 300000, 36, 17.99)[0]
    assert ft.proposed_override(sc, "approve", 300000, 35, 18)[0] == ["term_changed"]
    sc.features["term_months"] = sc.rec_term = 12
    assert ft.proposed_override(sc, "approve", 100000, 12, 18)[0] == ["pdn_band_changed"]
    sc.recommendation = "reject"
    sc.rec_amount = sc.rec_rate = sc.rec_term = None
    assert ft.proposed_override(sc, "approve", 300000, 36, 18)[0] == ["outcome_changed", "term_changed", "pdn_band_changed"]


def test_no_recommended_or_final_row_for_rejection_or_committee_proposal():
    sc = score()
    sc.recommendation = "reject"
    comp = ft.comparison(sc, decision(outcome="reject"))
    assert comp["recommended"] is comp["final"] is None
    assert ft.comparison(score(), decision(outcome="committee"))["final"] is None


def test_invalid_historical_terms_do_not_break_card_or_present_positive_pdn():
    comp = ft.comparison(score(), decision(term=0))
    assert comp["final"] is None
    comp = ft.comparison(score(), decision(rate=99.999))
    assert comp["final"] is None
