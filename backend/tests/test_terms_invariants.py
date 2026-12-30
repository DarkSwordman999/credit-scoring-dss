"""Engineering boundary fixtures, no training or statistical claim."""
from decimal import Decimal
from itertools import product as combinations
from pathlib import Path
import hashlib

import pytest
from creditdss.scoring import engine, scorecard, terms
from test_scoring import dossier

RULE = dict(risk_class="A", pdn_from=0, pdn_to=99, decision="approve", amount_factor=1, rate_add=0)
PRODUCT = dict(min_amount=10500, max_amount=20000, min_term=6, max_term=36, base_rate=10)


def rec(amount, term=12, rule=RULE, prod=PRODUCT):
    return engine.recommend("A", 0.2, amount, term, prod, [rule])


def test_audit_minimum_without_grid_intersection():
    r = rec(10500)
    assert r["recommendation"] == "reject"
    assert r["rec_amount"] is r["rec_term"] is r["rec_rate"] is None
    assert "пересечении" in r["terms_rejection_reason"]
    assert rec(11000)["rec_amount"] == 11000
    assert rec(11999.99)["rec_amount"] == 11000
    assert rec(10999.99)["recommendation"] == "reject"


def test_policy_snapshot_retains_terms_failure_without_fabricating_risk():
    r = engine.evaluate(dossier(application={"amount": 10500, "term_months": 12}, product=PRODUCT),
                        scorecard.default_params(), [], [["A", None]], [RULE])
    assert r["pd"] is not None and r["risk_class"] == "A"
    assert r["recommendation"] == "reject" and r["stop_factors"] == []
    assert r["policy_snapshot"]["basis"] == "matrix"
    assert r["policy_snapshot"]["rule"]["decision"] == "approve"
    assert r["policy_snapshot"]["terms_rejection_reason"]


@pytest.mark.parametrize("base,add", [(99, 2), (99.994, 0.001), (99.99, 0.01), (10, -10), (10, -11),
                                     (10, -9.995), (10, float("nan")), (10, float("inf"))])
def test_invalid_rate_before_or_after_rounding_never_approved(base, add):
    r = rec(12000, rule=dict(RULE, rate_add=add), prod=dict(PRODUCT, base_rate=base))
    assert r["recommendation"] == "reject" and r["rec_rate"] is None
    assert r["terms_rejection_reason"]


@pytest.mark.parametrize("term", [0, 5, 37, 12.5, True])
def test_invalid_term_never_approved(term):
    assert rec(12000, term=term)["recommendation"] == "reject"


def test_valid_border_rates_and_terms():
    assert rec(12000, term=6)["rec_term"] == 6
    assert rec(12000, term=36)["rec_term"] == 36
    assert rec(12000, rule=dict(RULE, rate_add=-9.99))["rec_rate"] == 0.01
    assert rec(12000, rule=dict(RULE, rate_add=0.01), prod=dict(PRODUCT, base_rate=99.98))["rec_rate"] == 99.99


def test_legacy_multiplier_target_clamped_but_never_above_request():
    assert rec(40000, rule=dict(RULE, amount_factor=0.6), prod=dict(PRODUCT, min_amount=30000, max_amount=100000))["rec_amount"] == 30000
    assert rec(11000, rule=dict(RULE, amount_factor=0.6))["rec_amount"] == 11000
    assert rec(10000)["recommendation"] == "reject"
    assert rec(12000, rule=dict(RULE, amount_factor=0))["recommendation"] == "reject"


def test_exhaustive_bounded_grid_invariant():
    checked = 0
    for lower, upper_delta, request, factor, rate, add, term in combinations(
        (1, 1000, 1000.01, 10500, 11000), (0, 499.99, 10000),
        (1, 999.99, 1000, 10500, 11000, 12345.67, 20000), (.3, .7, 1),
        (0.01, 10, 99.99), (-1, 0, 1), (6, 12, 36, 37),
    ):
        prod = dict(PRODUCT, min_amount=lower, max_amount=round(lower+upper_delta,2), base_rate=rate)
        r = rec(request, term=term, rule=dict(RULE, amount_factor=factor, rate_add=add), prod=prod)
        if r["recommendation"] in ("approve", "approve_changed"):
            assert Decimal(str(r["rec_amount"])) % 1000 == 0
            assert lower <= r["rec_amount"] <= min(request, prod["max_amount"])
            assert r["rec_term"] == term and 6 <= term <= 36
            assert 0 < r["rec_rate"] < 100
            assert terms.validate_terms(prod, r["rec_amount"], r["rec_term"], r["rec_rate"],
                                        requested_amount=request, require_grid=True) is None
            assert terms.validate_terms(prod, r["rec_amount"], r["rec_term"], r["rec_rate"]) is None
        else:
            assert r["rec_amount"] is r["rec_term"] is r["rec_rate"] is None
            assert r["terms_rejection_reason"]
        checked += 1
    assert checked == 11340


def test_product_validator_uses_money_cent_limits_and_shared_manual_contract():
    assert terms.validate_product(dict(PRODUCT, min_amount=10500, max_amount=10999.99), require_grid=True)
    assert terms.validate_product(dict(PRODUCT, max_amount=10**12), require_grid=True)
    assert terms.validate_product(dict(PRODUCT, min_amount=float("nan")))
    assert terms.validate_product(dict(PRODUCT, min_amount=10500.001))
    assert terms.validate_terms(PRODUCT, 10500, 6, 10) is None  # manual override is still permitted
    assert terms.validate_terms(PRODUCT, 10500, 6, 10, require_grid=True)
    assert terms.validate_terms(PRODUCT, 10500, 6, 100)
    assert terms.validate_terms(PRODUCT, 10500, 6, 0.001)
    assert terms.validate_terms(PRODUCT, 10500.001, 6, 10)
    assert terms.validate_terms(PRODUCT, 10500, 6.5, 10)


def test_standalone_basic_uses_identical_pure_terms_contract():
    repo = Path(__file__).resolve().parents[2]
    full = Path(terms.__file__).read_bytes()
    basic = (repo / "editions/basic/app/terms.py").read_bytes()
    # Normalize CRLF for Windows checkouts; source must otherwise be identical.
    assert hashlib.sha256(full.replace(b"\r\n", b"\n")).digest() == hashlib.sha256(basic.replace(b"\r\n", b"\n")).digest()


def test_registration_persists_reason_and_preserves_authorized_override(client, login, monkeypatch):
    from creditdss.services import integration
    from test_applications import CLEAN_BKI, create, register
    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, raw={"test": True}))
    monkeypatch.setattr(integration, "demo_abs", lambda subject: integration._normalize_abs(
        {"is_client": True, "client_since_months": 30, "salary_project": True, "salary_avg": 120000}))
    p = client.post("/api/nsi/products", json=dict(PRODUCT, name="Grid boundary integration"), headers=login("admin"))
    assert p.status_code == 200, p.text
    created = create(client, login, application={"amount": 10500, "term_months": 12, "product_id": p.json()["id"]})
    response = register(client, login, created["id"])
    assert response.status_code == 200, response.text
    sc = response.json()["scoring"]
    assert sc["recommendation"] == "reject" and sc["rec_amount"] is None
    assert sc["policy_snapshot"]["terms_rejection_reason"]
    denied = client.post(f"/api/applications/{created['id']}/decision", headers=login("underwriter"),
                         json={"reviewed_scoring_id": sc["id"], "outcome":"approve", "amount":10000, "term_months":12, "rate":10,
                               "comment":"Обоснование ручного рассмотрения заявки в пределах установленной политики"})
    assert denied.status_code == 400
    # Non-grid manual override remains allowed if the actual product terms are valid and a reason is recorded.
    approved = client.post(f"/api/applications/{created['id']}/decision", headers=login("underwriter"),
                           json={"reviewed_scoring_id": sc["id"], "outcome":"approve", "amount":10500, "term_months":12, "rate":10,
                                 "comment":"Обоснование ручного рассмотрения заявки в пределах установленной политики"})
    assert approved.status_code == 200, approved.text
