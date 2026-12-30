"""Acceptance of affordability/terms in the real API with linked scoring and revisions.

Controlled BKI/ABS engineering fixtures: no actual customer data or model training.
"""
import pytest
from creditdss.models import Decision, Loan
from creditdss.services import integration
from factories import application_body
from test_applications import CLEAN_BKI


@pytest.fixture
def approved_policy_input(client, login, monkeypatch):
    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, monthly_payments=10000, raw={"test": True}))
    monkeypatch.setattr(integration, "demo_abs", lambda subject: integration._normalize_abs(
        {"is_client": True, "client_since_months": 30, "salary_project": True, "salary_avg": 60000}))
    # Force class A for the deterministic rule-comparison scenario, not evidence
    # of model quality. All terms and affordability are computed normally.
    from creditdss.scoring import scorecard
    monkeypatch.setattr(scorecard, "pd_from_score", lambda *args: .01)
    p = client.post("/api/nsi/products", json={"name":"Affordability boundary fixture","min_amount":30000,
                    "max_amount":3000000,"min_term":6,"max_term":84,"base_rate":18}, headers=login("admin"))
    assert p.status_code == 200, p.text
    p = p.json()
    r = client.post("/api/applications", json=application_body(application={"product_id":p["id"],"amount":300000,"term_months":36},
                    employment={"income_confirmed":60000}), headers=login("officer"))
    assert r.status_code == 200, r.text
    draft = r.json()
    assert draft["terms_comparison"]["basis_status"] == "no_scoring"
    assert draft["terms_comparison"]["requested"]["monthly_payment"] == 10845.72
    assert draft["terms_comparison"]["requested"]["pdn"] is None
    registration = client.post(f"/api/applications/{draft['id']}/register", params={"expected_revision_id":draft["revision_id"]},
                               headers=login("officer"))
    assert registration.status_code == 200, registration.text
    card = registration.json()
    assert card["status"] == "review" and card["scoring"]["recommendation"] == "approve", card
    sc = card["scoring"]
    assert sc["rec_rate"] == 18 and sc["rec_amount"] == 300000 and sc["rec_term"] == 36
    c = card["terms_comparison"]
    assert c["income"] == 60000 and c["income_source"] == "abs_salary" and c["existing_monthly_payments"] == 10000
    assert c["scoring_id"] == sc["id"] and c["requested"]["pdn"] == pytest.approx(.34742864434625)
    assert c["requested"] == c["recommended"] and c["final"] is None
    return card, p


def test_term_change_and_pdn_band_change_require_comment_and_pin_final(client, login, session, approved_policy_input):
    card, p = approved_policy_input
    decision_url = f"/api/applications/{card['id']}/decision"
    form = {"outcome":"approve","amount":300000,"term_months":12,"rate":18,
            "reviewed_scoring_id":card["scoring"]["id"]}
    r = client.post(decision_url, json=form, headers=login("underwriter"))
    assert r.status_code == 400, r.text
    assert r.json()["override_reasons"] == ["term_changed","pdn_band_changed"]
    assert r.json()["proposed_terms"]["monthly_payment"] == 27504
    assert r.json()["proposed_terms"]["pdn"] == pytest.approx(.62506663119781)
    assert session.query(Decision).filter_by(application_id=card["id"]).count() == 0
    accepted = client.post(decision_url, json=dict(form,comment="Проверен новый срок и новая нагрузка; осознанное решение сотрудника."),
                           headers=login("underwriter"))
    assert accepted.status_code == 200, accepted.text
    after = accepted.json()
    assert after["status"] == "approved"
    c = after["terms_comparison"]
    assert c["scoring_id"] == card["scoring"]["id"]
    assert c["requested"]["pdn"] == pytest.approx(.34742864434625)
    assert c["final"]["pdn"] == pytest.approx(.62506663119781)
    # A later catalog edit must not change the pinned terms or prevent issuing
    # an already valid approved decision under its original product revision.
    new = {k:p[k] for k in ("name","max_amount","min_term","max_term","base_rate","active")}
    new["min_amount"] = 400000
    updated = client.put(f"/api/nsi/products/{p['id']}", json=new, headers=login("admin"))
    assert updated.status_code == 200, updated.text
    issued = client.post(f"/api/applications/{card['id']}/issue", headers=login("officer"))
    assert issued.status_code == 200, issued.text
    assert issued.json()["status"] == "issued" and issued.json()["terms_comparison"] == c
    loan = session.query(Loan).filter_by(application_id=card["id"]).one()
    assert float(loan.amount) == 300000 and loan.term_months == 12 and loan.rate == 18


def test_manual_conditions_use_validator_before_mutation(client, login, session, approved_policy_input):
    card, _ = approved_policy_input
    form = {"outcome":"approve","amount":300000,"term_months":36,"rate":18,
            "reviewed_scoring_id":card["scoring"]["id"], "comment":"Детальное обоснование ручного рассмотрения."}
    url = f"/api/applications/{card['id']}/decision"
    for patch in ({"rate":99.999}, {"rate":.001}, {"amount":300000.001}, {"amount":29999.99}, {"term_months":85}):
        r = client.post(url, json=dict(form,**patch), headers=login("underwriter"))
        assert r.status_code == 400, r.text
    assert session.query(Decision).filter_by(application_id=card["id"]).count() == 0
    # Unlike automatic recommendations, human amounts may stay non-grid within
    # a pinned product's limits. Existing override rules still require comment.
    r = client.post(url, json=dict(form,amount=300000.50), headers=login("underwriter"))
    assert r.status_code == 200, r.text
    assert r.json()["terms_comparison"]["final"]["amount"] == 300000.50


def test_no_basis_manual_requires_comment_but_does_not_invent_final_pdn(client, login, monkeypatch):
    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, monthly_payments=10000, raw={"test": True}))
    monkeypatch.setattr(integration, "demo_abs", lambda subject: integration._normalize_abs(
        {"is_client": False, "client_since_months": 0, "salary_project": False, "salary_avg": 0}))
    draft_response = client.post("/api/applications", json=application_body(
        employment={"employment_type":"unemployed","income_confirmed":0}), headers=login("officer"))
    assert draft_response.status_code == 200, draft_response.text
    draft = draft_response.json()
    r = client.post(f"/api/applications/{draft['id']}/register", params={"expected_revision_id":draft["revision_id"]},
                    headers=login("officer"))
    assert r.status_code == 200, r.text
    card = r.json()
    sc = card["scoring"]
    assert sc["recommendation"] == "reject"
    url = f"/api/applications/{card['id']}/decision"
    form = {"outcome":"approve","amount":300000,"term_months":36,"rate":18,"reviewed_scoring_id":sc["id"]}
    r = client.post(url, json=form, headers=login("underwriter"))
    assert r.status_code == 400, r.text
    assert "financial_basis_missing" in r.json()["override_reasons"]
    assert r.json()["proposed_terms"]["pdn"] is None
    # Missing basis is explicit and requires human justification, not a second
    # automatic rejection of the published recommendation.
    r = client.post(url, json=dict(form,comment="Данные нагрузки требуют ручной сверки; решение оператора."), headers=login("underwriter"))
    assert r.status_code == 200, r.text
    assert r.json()["terms_comparison"]["basis_status"] == "missing_income"
    assert r.json()["terms_comparison"]["final"]["pdn"] is None


def test_issue_revalidates_saved_conditions_before_abs_side_effect(client, login, session, monkeypatch, approved_policy_input):
    card, _ = approved_policy_input
    r = client.post(f"/api/applications/{card['id']}/decision", json={"outcome":"approve","amount":300000,"term_months":36,
                    "rate":18,"reviewed_scoring_id":card["scoring"]["id"]}, headers=login("underwriter"))
    assert r.status_code == 200, r.text
    # An engineering corruption fixture: simulate an invalid historical rate
    # at storage boundary. The validator must block BEFORE creating a loan or
    # any outbound ABS operation; no real records touched.
    d = session.query(Decision).filter_by(application_id=card["id"]).one()
    d.rate = 101
    session.commit()
    calls = []
    monkeypatch.setattr(integration,"abs_send_approved",lambda *args,**kwargs: calls.append((args,kwargs)))
    r = client.post(f"/api/applications/{card['id']}/issue", headers=login("officer"))
    assert r.status_code == 400, r.text
    assert calls == []
    assert session.query(Loan).filter_by(application_id=card["id"]).count() == 0


def test_committee_uses_same_term_and_band_comment_policy(client, login, session, approved_policy_input):
    from creditdss.models import User
    card, _ = approved_policy_input
    specialist = session.query(User).filter_by(login="underwriter").one()
    specialist.limit_amount = 200000
    session.commit()
    form = {"outcome":"approve","amount":300000,"term_months":36,"rate":18,"reviewed_scoring_id":card["scoring"]["id"]}
    r = client.post(f"/api/applications/{card['id']}/decision", json=form, headers=login("underwriter"))
    assert r.status_code == 200 and r.json()["status"] == "committee", r.text
    assert r.json()["terms_comparison"]["final"] is None
    url = f"/api/applications/{card['id']}/committee"
    r = client.post(url, json=dict(form,term_months=12), headers=login("head"))
    assert r.status_code == 400 and r.json()["override_reasons"] == ["term_changed","pdn_band_changed"]
    r = client.post(url, json=dict(form,term_months=12,comment="Комитет отдельно изучил срок и новую долговую нагрузку."), headers=login("head"))
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    assert r.json()["terms_comparison"]["final"]["pdn"] == pytest.approx(.62506663119781)
