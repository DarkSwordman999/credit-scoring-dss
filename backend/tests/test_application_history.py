"""Transactional historical evidence on disposable test DBs only."""
import copy
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from creditdss import appsettings, db
from creditdss.models import Application, ApplicationRevision, Decision, IssuanceIntent, Loan, Product, ScoringResult
from creditdss.services import integration
from factories import application_body
from test_applications import clean_bureau, register


def _create(client, login, body=None):
    response = client.post("/api/applications", json=body or application_body(), headers=login("officer"))
    assert response.status_code == 200, response.text
    return response.json()


def _decision(score, **extra):
    return {"reviewed_scoring_id": score["id"], "outcome": score["recommendation"],
            "amount": score["rec_amount"], "term_months": score["rec_term"], "rate": score["rec_rate"], **extra}


def test_two_tabs_frozen_revision_and_exact_score(client, login, session, clean_bureau):
    body = application_body()
    a = _create(client, login, body)
    path = f"/api/applications/{a['id']}"
    expected = a["revision_id"]
    revised = copy.deepcopy(body)
    revised["application"]["amount"] = 350000
    revised["expected_revision_id"] = expected
    response = client.put(path, json=revised, headers=login("officer"))
    assert response.status_code == 200, response.text
    current = response.json()
    assert current["revision_id"] != expected
    assert client.put(path, json=revised, headers=login("officer")).status_code == 409
    assert client.post(path + "/register", params={"expected_revision_id": expected}, headers=login("officer")).status_code == 409
    reg = register(client, login, a["id"])
    assert reg.status_code == 200, reg.text
    card = reg.json()
    assert card["revision_status"] == "registered"
    old = card["scoring"]
    original = session.get(ScoringResult, old["id"])
    assert original.application_revision_id == card["revision_id"]
    assert original.evaluation_snapshot["product"]["base_rate"] == card["product_snapshot"]["base_rate"]
    # Product changes after registration must not rewrite score input or
    # recommendation. Rescore uses current risk policy but frozen product.
    prod = session.get(Product, body["application"]["product_id"])
    prod.base_rate += 2
    session.commit()
    again = client.post(path + "/rescore", headers=login("underwriter"))
    assert again.status_code == 200, again.text
    new = again.json()["scoring"]
    assert new["id"] != old["id"] and new["rec_rate"] == old["rec_rate"]
    assert client.post(path + "/decision", json=_decision(old), headers=login("underwriter")).status_code == 409
    missing = _decision(new)
    missing.pop("reviewed_scoring_id")
    assert client.post(path + "/decision", json=missing, headers=login("underwriter")).status_code == 409
    decided = client.post(path + "/decision", json=_decision(new), headers=login("underwriter"))
    assert decided.status_code == 200, decided.text
    d = decided.json()["decisions"][-1]
    assert d["scoring_result_id"] == new["id"] and d["application_revision_id"] == card["revision_id"]
    rows = session.query(ApplicationRevision).filter_by(application_id=a["id"]).order_by(ApplicationRevision.revision_no).all()
    assert [r.stage for r in rows] == ["draft", "draft", "registered"]
    assert [r.snapshot["application"]["amount"] for r in rows] == [300000, 350000, 350000]
    # No extra raw identity/contact/dossier copies.
    assert set(rows[0].snapshot["client"]) == {"birth_date", "citizenship"}
    assert "passport" not in repr(rows[0].snapshot) and "phone" not in repr(rows[0].snapshot)
    with pytest.raises(DBAPIError), db.engine().begin() as conn:
        conn.execute(text("UPDATE application_revisions SET stage='draft' WHERE id=:id"), {"id": rows[-1].id})
    with pytest.raises(DBAPIError), db.engine().begin() as conn:
        conn.execute(text("DELETE FROM application_revisions WHERE id=:id"), {"id": rows[0].id})


def test_repeat_client_does_not_replace_prior_risk_snapshot(client, login, session, clean_bureau):
    body = application_body()
    a = _create(client, login, body)
    path = f"/api/applications/{a['id']}"
    reg = register(client, login, a["id"]).json()
    score = reg["scoring"]
    assert client.post(path + "/decision", headers=login("underwriter"),
                       json=_decision(score, outcome="reject", comment="Документы не подтвердили условия анкеты")).status_code == 200
    updated = copy.deepcopy(body)
    updated["client"]["birth_date"] = "1969-01-01"
    updated["client"]["first_name"] = "Иван"
    updated["employment"]["income_confirmed"] = 70000
    b = _create(client, login, updated)
    previous = client.get(path, headers=login("underwriter")).json()
    assert previous["client"]["birth_date"] == body["client"]["birth_date"]
    assert previous["identity_is_current"] is True
    assert previous["client"]["first_name"] == "Иван"
    assert previous["employment"]["income_confirmed"] == 120000
    assert previous["revision_id"] == reg["revision_id"]
    assert b["id"] != a["id"]
    assert session.query(Application).count() == 2


def test_abs_timeout_intent_is_durable_and_retry_same_payload(client, login, session, clean_bureau, monkeypatch):
    a = _create(client, login)
    path = f"/api/applications/{a['id']}"
    sc = register(client, login, a["id"]).json()["scoring"]
    decision = client.post(path + "/decision", json=_decision(sc), headers=login("underwriter"))
    assert decision.status_code == 200, decision.text
    calls = []
    def send(payload, mode, url, *, operation_id):
        # Intent must be observable in a separate committed session before ABS.
        with db.session("autocommit") as observed:
            intent = observed.query(IssuanceIntent).filter_by(application_id=a["id"]).one()
            assert intent.operation_id == operation_id
        calls.append((copy.deepcopy(payload), operation_id))
        if len(calls) == 1:
            raise integration.Unavailable("response lost")
        return "fixture-abs-1"
    monkeypatch.setattr(integration, "abs_send_approved", send)
    assert client.post(path + "/issue", headers=login("officer")).status_code == 503
    pending = client.get(path, headers=login("officer")).json()
    assert pending["issuance"]["status"] == "pending_reconciliation" and pending["loan"] is None
    assert "refuse" not in pending["actions"]
    assert client.post(path + "/refuse", json={"comment": "отказ"}, headers=login("officer")).status_code == 409
    # Changing the configured destination must not replay an uncertain issue
    # against another provider with the same operation id.
    from creditdss.config import get_settings
    monkeypatch.setattr(get_settings(), "integration_allowed_origins", "https://different.fixture")
    old_url = appsettings.get(session, "abs_url")
    appsettings.set_(session, "abs_url", "https://different.fixture")
    session.commit()
    assert client.post(path + "/issue", headers=login("officer")).status_code == 409
    assert len(calls) == 1
    appsettings.set_(session, "abs_url", old_url)
    session.commit()
    retry = client.post(path + "/issue", headers=login("officer"))
    assert retry.status_code == 200, retry.text
    assert calls[0] == calls[1]
    assert retry.json()["issuance"]["status"] == "confirmed"
    assert retry.json()["issuance"]["snapshot"]["scoring_result_id"] == sc["id"]
    assert session.query(IssuanceIntent).count() == session.query(Loan).count() == 1
    assert client.post(path + "/issue", headers=login("officer")).status_code == 409


@pytest.mark.demo
def test_legacy_loan_not_rewritten_and_unlinked_approval_blocked(client, login, session):
    old = session.query(Loan).first()
    assert old is not None and old.issuance_intent_id is None
    app = session.get(Application, old.application_id)
    response = client.get(f"/api/applications/{app.id}", headers=login("head"))
    assert response.status_code == 200
    assert response.json()["revision_status"] == "legacy_unknown"
    assert response.json()["loan"]["issuance_intent_id"] is None
    # Unit fixture represents a historical approved application whose link
    # never existed. No guessing a score from its time or recommendation.
    approved = session.query(Application).filter_by(status="review").first()
    sr = session.query(ScoringResult).filter_by(application_id=approved.id).first()
    user = session.get(Application, approved.id).officer
    approved.status = "approved"
    session.add(Decision(application_id=approved.id, user_id=user.id, stage="underwriter", outcome="approve",
                         recommendation=sr.recommendation, amount=300000, term_months=36, rate=15))
    session.commit()
    # use service directly: old officer may not be fixture login "officer"
    from creditdss.services import applications
    from creditdss.errors import Conflict
    with pytest.raises(Conflict, match="связки"), db.session("immediate") as s:
        applications.issue(s, s.get(type(user), user.id), s.get(Application, approved.id))
    assert session.query(IssuanceIntent).count() == 0
