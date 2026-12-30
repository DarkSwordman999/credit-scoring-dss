"""Жизненный цикл заявки через API: регистрация (С-1, С-2), сбор данных и повторы (С-3, С-4), скоринг,
решения (С-11, С-12), комитет, документы (П-3), выдача, уведомление, роли (С-17), журнал (С-18)."""
from datetime import date, datetime, timedelta

import pytest

from creditdss import appsettings
from creditdss.models import Application, AuditLog, BkiRequest, CreditReport, Loan, Notification, ScoringResult
from creditdss.services import integration

from factories import application_body

CLEAN_BKI = {"loans_count": 2, "active_loans": 1, "total_debt": 50000, "monthly_payments": 5000, "max_dpd": 0,
             "current_dpd": 0, "dpd30_12m": 0, "inquiries_6m": 1, "history_months": 48, "bankruptcy": False}


@pytest.fixture(autouse=True)
def clean_bureau(monkeypatch):
    """Детерминированные ответы БКИ и АБС для проверок процесса."""
    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, raw={"test": True}))
    monkeypatch.setattr(integration, "demo_abs", lambda subject: integration._normalize_abs(
        {"is_client": True, "client_since_months": 30, "salary_project": True, "salary_avg": 120000}))


def create(api, login, **over):
    r = api.post("/api/applications", json=application_body(**over), headers=login("officer"))
    assert r.status_code == 200, r.text
    return r.json()


def register(client, login, app_id):
    card = client.get(f"/api/applications/{app_id}", headers=login("officer")).json()
    return client.post(f"/api/applications/{app_id}/register", headers=login("officer"),
                       params={"expected_revision_id": card["revision_id"]} if card["revision_id"] else {})


def test_full_cycle_approve_and_issue(client, login, session):
    app = create(client, login)
    assert app["status"] == "draft" and app["number"].startswith("КЗ-")
    r = register(client, login, app["id"])
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["status"] == "review"
    assert card["credit_report"]["found"] and card["abs"]["salary_project"]
    assert {v["check"] for v in card["verifications"]} == {"passport", "stoplist", "rosfin"}
    sc = card["scoring"]
    assert sc["recommendation"] == "approve" and sc["risk_class"] in ("A", "B") and sc["pd"] < 0.05
    assert len(sc["features"]) >= 30
    assert card["actions"] == ["upload", "refuse"]

    uw = client.get(f"/api/applications/{app['id']}", headers=login("underwriter")).json()
    assert "decide" in uw["actions"]
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": "approve", "amount": sc["rec_amount"], "term_months": sc["rec_term"],
                          "rate": sc["rec_rate"]})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    n = session.query(Notification).filter_by(application_id=app["id"]).one()
    assert "одобрен" in n.text and n.channel == "sms"

    borrower = session.get(Application, app["id"]).client
    issued_date = borrower.passport_issued
    borrower.passport_issued = None
    session.commit()
    blocked = client.post(f"/api/applications/{app['id']}/issue", headers=login("officer"))
    assert blocked.status_code == 400
    assert "не указана дата выдачи паспорта" in blocked.json()["errors"]
    borrower.passport_issued = issued_date
    session.commit()

    r = client.post(f"/api/applications/{app['id']}/issue", headers=login("officer"))
    assert r.json()["status"] == "issued"
    loan = session.query(Loan).filter_by(application_id=app["id"]).one()
    assert loan.contract_number == "КД-" + app["number"].removeprefix("КЗ-")
    actions = [a.action for a in session.query(AuditLog).filter_by(entity_id=app["number"]).order_by(AuditLog.id)]
    assert actions[0] == "Создание заявки" and "Кредит выдан" in actions


def test_registration_requires_consents_and_valid_fields(client, login):
    app = create(client, login, consents=[], application={"amount": 10_000_000})
    r = register(client, login, app["id"])
    assert r.status_code == 400
    errors = r.json()["errors"]
    assert any("персональных данных" in e for e in errors)
    assert any("БКИ" in e for e in errors)
    assert any("сумма" in e for e in errors)
    expired = (date.today() - timedelta(days=1)).isoformat()
    app = create(client, login, consents=[{"kind": "pd", "signed_at": "2025-01-01", "valid_until": expired},
                                          {"kind": "bki", "signed_at": "2025-01-01", "valid_until": expired}])
    assert register(client, login, app["id"]).status_code == 400


def test_incomplete_draft_cannot_be_registered(client, login):
    app = create(client, login, client={"passport_issued": None, "reg_address": " "},
                 employment={"employer": "", "position": ""})
    response = register(client, login, app["id"])
    assert response.status_code == 400
    assert set(response.json()["errors"]) == {
        "не указана дата выдачи паспорта", "не указан адрес регистрации",
        "не указан работодатель", "не указана должность",
    }


def test_pensioner_does_not_need_an_employer(client, login):
    app = create(client, login, employment={"employment_type": "pensioner", "employer": "", "position": ""})
    response = register(client, login, app["id"])
    assert response.status_code == 200, response.text


def test_bad_passport_format_rejected(client, login):
    body = application_body(client={"passport_series": "70AB"})
    r = client.post("/api/applications", json=body, headers=login("officer"))
    assert r.status_code == 422


def test_bki_unavailable_retries_then_scores(client, login, session, monkeypatch):
    def down(subject):
        raise integration.Unavailable("БКИ: сервис временно недоступен")
    monkeypatch.setattr(integration, "demo_bki", down)
    app = create(client, login)
    card = register(client, login, app["id"]).json()
    assert card["status"] == "collecting"
    assert card["collection"]["status"] == "pending" and card["collection"]["attempts"] == 1

    from creditdss import db
    from creditdss.services import applications
    with db.session() as s:            # время повтора ещё не пришло
        assert applications.retry_due(s) == 0
        req = s.query(BkiRequest).filter_by(application_id=app["id"]).one()
        req.next_attempt_at = datetime.now() - timedelta(seconds=1)
        s.commit()
        assert applications.retry_due(s) == 1
        s.commit()
        req = s.query(BkiRequest).filter_by(application_id=app["id"]).one()
        assert req.attempts == 2 and req.status == "pending"
        req.next_attempt_at = datetime.now() - timedelta(seconds=1)
        s.commit()
        applications.retry_due(s)
        s.commit()
        req = s.query(BkiRequest).filter_by(application_id=app["id"]).one()
        assert req.attempts == 3 and req.status == "failed"   # три попытки (С-3)

    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, raw={}))
    r = client.post(f"/api/applications/{app['id']}/collect", headers=login("officer"))
    assert r.json()["status"] == "review"


def test_next_scheduled_bureau_attempt_recovers_without_duplicates(client, login, session, monkeypatch):
    from creditdss.scheduler import job_retry

    def down(subject):
        raise integration.Unavailable("БКИ временно недоступно")

    monkeypatch.setattr(integration, "demo_bki", down)
    app = create(client, login)
    card = register(client, login, app["id"]).json()
    assert card["status"] == "collecting" and card["scoring"] is None
    pending = session.query(BkiRequest).filter_by(application_id=app["id"]).one()
    assert pending.status == "pending" and pending.attempts == 1
    assert pending.next_attempt_at > datetime.now()
    pending.next_attempt_at = datetime.now() - timedelta(seconds=1)
    session.commit()

    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, raw={"test": True}))
    job_retry()
    job_retry()
    session.expire_all()
    assert pending.status == "ok" and pending.next_attempt_at is None and pending.attempts == 1
    card = client.get(f"/api/applications/{app['id']}", headers=login("officer")).json()
    assert card["status"] == "review" and card["scoring"] is not None
    assert session.query(BkiRequest).filter_by(application_id=app["id"]).count() == 1
    assert session.query(CreditReport).filter_by(application_id=app["id"]).count() == 1
    assert session.query(ScoringResult).filter_by(application_id=app["id"]).count() == 1


def test_decision_differs_requires_comment(client, login):
    app = create(client, login)
    sc = register(client, login, app["id"]).json()["scoring"]
    url = f"/api/applications/{app['id']}/decision"
    r = client.post(url, headers=login("underwriter"), json={"reviewed_scoring_id": sc["id"], "outcome": "reject", "comment": "коротко"})
    assert r.status_code == 400 and "С-11" in r.json()["detail"]
    r = client.post(url, headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": "approve", "amount": sc["rec_amount"], "term_months": 36,
                          "rate": sc["rec_rate"] - 3, "comment": "мало"})
    assert r.status_code == 400
    r = client.post(url, headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": "reject", "comment": "Клиент не подтвердил место работы по телефону"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert r.json()["refusal_reasons"] is not None


def test_over_limit_goes_to_committee(client, login, session):
    app = create(client, login, application={"amount": 800000, "term_months": 60})
    sc = register(client, login, app["id"]).json()["scoring"]
    assert sc["recommendation"] != "reject"
    amount = sc["rec_amount"]
    assert amount > 500000
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": sc["recommendation"], "amount": amount, "term_months": 60, "rate": sc["rec_rate"]})
    assert r.json()["status"] == "committee"
    # андеррайтер больше не решает, решает руководитель
    assert client.post(f"/api/applications/{app['id']}/committee", headers=login("underwriter"),
                       json={"outcome": "approve"}).status_code == 403
    r = client.post(f"/api/applications/{app['id']}/committee", headers=login("head"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": sc["recommendation"], "amount": amount, "term_months": 60,
                          "rate": sc["rec_rate"]})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    stages = [d["stage"] for d in r.json()["decisions"]]
    assert stages == ["underwriter", "committee"]
    issue = f"/api/applications/{app['id']}/issue"
    assert client.post(issue, headers=login("underwriter")).status_code == 403
    issued = client.post(issue, headers=login("officer"))
    assert issued.status_code == 200 and issued.json()["status"] == "issued"
    assert issued.json()["loan"]["contract_number"]
    assert client.post(issue, headers=login("officer")).status_code == 409
    assert session.query(Loan).filter_by(application_id=app["id"]).count() == 1


def test_stop_factor_reject_reason_for_client(client, login, session):
    app = create(client, login, client={"birth_date": (date.today() - timedelta(days=19 * 366)).isoformat()})
    sc = register(client, login, app["id"]).json()["scoring"]
    assert sc["recommendation"] == "reject" and sc["stop_factors"][0]["code"] == "SF01"
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"), json={"reviewed_scoring_id": sc["id"], "outcome": "reject"})
    assert r.json()["status"] == "rejected"
    n = session.query(Notification).filter_by(application_id=app["id"]).one()
    assert "возраст" not in n.text.lower()
    assert "не раскрывается" in n.text.lower() and n.status == "simulated"


def test_documents_and_request_docs(client, login):
    app = create(client, login)
    files = {"file": ("паспорт.pdf", b"%PDF-1.4 test", "application/pdf")}
    r = client.post(f"/api/applications/{app['id']}/documents", headers=login("officer"), data={"kind": "паспорт"},
                    files=files)
    assert r.status_code == 200 and r.json()["documents"][0]["filename"] == "паспорт.pdf"
    bad = client.post(f"/api/applications/{app['id']}/documents", headers=login("officer"), data={"kind": "x"},
                      files={"file": ("a.exe", b"MZ", "application/octet-stream")})
    assert bad.status_code == 400
    spoof = client.post(f"/api/applications/{app['id']}/documents", headers=login("officer"), data={"kind": "x"},
                        files={"file": ("bad.pdf", b"not a PDF", "application/pdf")})
    assert spoof.status_code == 400
    doc_id = r.json()["documents"][0]["id"]
    dl = client.get(f"/api/applications/{app['id']}/documents/{doc_id}", headers=login("underwriter"))
    assert dl.status_code == 200 and dl.content == b"%PDF-1.4 test"

    sc = register(client, login, app["id"]).json()["scoring"]
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": "docs", "comment": "Справка 2-НДФЛ за 6 месяцев"})
    assert r.json()["status"] == "docs_required"
    r = client.post(f"/api/applications/{app['id']}/documents", headers=login("officer"), data={"kind": "справка"},
                    files={"file": ("справка.png", b"\x89PNG\r\n\x1a\n", "image/png")})
    assert r.status_code == 200
    r = client.post(f"/api/applications/{app['id']}/return", headers=login("officer"))
    assert r.json()["status"] == "review" and len(r.json()["scoring_history"]) == 2


def test_roles(client, login):
    app = create(client, login)
    assert client.post("/api/applications", json=application_body(), headers=login("underwriter")).status_code == 403
    assert client.get(f"/api/applications/{app['id']}", headers=login("admin")).status_code == 403
    masked = client.get(f"/api/applications/{app['id']}", headers=login("analyst")).json()
    assert masked["client"]["passport_number"] == "******"
    register(client, login, app["id"])
    assert client.post(f"/api/applications/{app['id']}/decision", headers=login("head"),
                       json={"outcome": "reject"}).status_code == 403


def test_edit_only_draft(client, login):
    app = create(client, login)
    body = application_body(application={"amount": 400000})
    body["expected_revision_id"] = app["revision_id"]
    r = client.put(f"/api/applications/{app['id']}", json=body, headers=login("officer"))
    assert r.status_code == 200 and r.json()["application"]["amount"] == 400000
    register(client, login, app["id"])
    assert client.put(f"/api/applications/{app['id']}", json=body, headers=login("officer")).status_code == 409


def test_scoring_service_fallback(client, login, session, monkeypatch):
    """Сервис скоринга недоступен — оценка по резервной методике с пометкой (ПР 4, табл. 4.3)."""
    from creditdss.config import get_settings
    monkeypatch.setattr(get_settings(), "scoring_url", "http://127.0.0.1:9")
    monkeypatch.setattr(get_settings(), "scoring_key", "test-scoring")
    app = create(client, login)
    sc = register(client, login, app["id"]).json()["scoring"]
    assert sc["fallback"] is True and sc["model_version"] is None


def test_list_and_search(client, login):
    a = create(client, login)
    r = client.get("/api/applications", params={"q": a["number"]}, headers=login("underwriter")).json()
    assert r["total"] == 1 and r["items"][0]["number"] == a["number"]
    r = client.get("/api/applications", params={"status": ["draft"]}, headers=login("officer")).json()
    assert r["total"] >= 1
    found = client.get("/api/applications/clients/search", headers=login("officer"),
                       params={"passport_series": "7015",
                               "passport_number": application_body()["client"]["passport_number"]})
    assert found.status_code == 200


def test_audit_log_is_read_only(session):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    session.execute(text("INSERT INTO audit_log (created_at, user_login, action, entity, entity_id, changes) "
                         "VALUES (CURRENT_TIMESTAMP, 't', 'проверка', '', '', '{}')"))
    with pytest.raises(DBAPIError):
        session.execute(text("UPDATE audit_log SET action = 'подмена'"))
    with pytest.raises(DBAPIError):
        session.execute(text("DELETE FROM audit_log"))


def test_settings_validation(client, login, session):
    h = login("admin")
    assert client.put("/api/admin/settings", json={"bki_retries": 0}, headers=h).status_code == 400
    assert client.put("/api/admin/settings", json={"risk_classes": [["A", 0.5], ["B", 0.1], ["C", None]]},
                      headers=h).status_code == 400
    r = client.put("/api/admin/settings", json={"bki_retries": 5}, headers=h)
    assert r.status_code == 200 and r.json()["values"]["bki_retries"] == 5
    assert appsettings.get(session, "bki_retries") == 5


def test_search_binds_names_and_data_view_masks_passport_details(client, login):
    create(client, login, client={"last_name": "O'Connor"})
    create(client, login, client={"last_name": "ORiley"})
    head = login("head")
    result = client.get("/api/clients", headers=head, params={"q": "O'Connor"})
    assert result.status_code == 200
    assert result.json()["total"] == 1
    assert "O'Connor" in result.json()["items"][0]["full_name"]
    assert client.get("/api/clients", headers=head, params={"q": "O'Brien"}).json()["total"] == 0

    analyst = login("analyst")
    table = "/api/data/tables/clients"
    response = client.get(table, headers=analyst)
    assert response.status_code == 200
    assert response.json()["items"]
    for row in response.json()["items"]:
        assert row["passport_series"] == row["passport_issued"] == "***"
    denied = client.get(table, headers=analyst, params={"column": "passport_series", "value": "7015"})
    assert denied.status_code == 400


def test_active_duplicate_and_new_after_final(client, login, session):
    from creditdss.models import Client, Employment
    body = application_body()
    h = login("officer")
    first = client.post("/api/applications", json=body, headers=h).json()
    assert first["status"] == "draft"
    res = client.post("/api/applications", json=body, headers=h)
    assert res.status_code == 409 and "незавершённая" in res.json()["detail"]
    assert session.query(Application).count() == 1
    assert session.query(Employment).count() == 1
    assert session.query(Client).count() == 1
    assert client.put(f"/api/applications/{first['id']}", json={**body, "expected_revision_id": first["revision_id"]}, headers=h).status_code == 200
    assert client.post(f"/api/applications/{first['id']}/refuse", json={"comment": "Клиент отменил черновик"}, headers=h).status_code == 200
    second = client.post("/api/applications", json=body, headers=h)
    assert second.status_code == 200
    session.expire_all()
    assert session.query(Client).count() == 1
    assert [a.status for a in session.query(Application).order_by(Application.id)] == ["client_refused", "draft"]


def test_concurrent_application_same_identity(client, login, session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from creditdss.models import Client, Employment
    h = login("officer")
    body = application_body()
    gate = Barrier(2)
    def submit(_):
        gate.wait(timeout=10)
        return client.post("/api/applications", json=body, headers=h)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, range(2)))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert session.query(Application).count() == 1
    assert session.query(Employment).count() == 1
    assert session.query(Client).count() == 1


def test_draft_reassignment_rejected_and_index_enforced(client, login, session):
    from sqlalchemy.exc import IntegrityError
    from creditdss import db
    h = login("officer")
    body1, body2 = application_body(), application_body()
    a = client.post("/api/applications", json=body1, headers=h).json()
    b = client.post("/api/applications", json=body2, headers=h).json()
    assert client.put(f"/api/applications/{b['id']}", json={**body1, "expected_revision_id": b["revision_id"]}, headers=h).status_code == 409
    session.expire_all()
    first, second = session.get(Application, a["id"]), session.get(Application, b["id"])
    assert first.client_id != second.client_id
    with db.session("immediate") as s:
        item = s.get(Application, second.id)
        item.client_id = first.client_id
        with pytest.raises(IntegrityError):
            s.flush()
        s.rollback()


def test_concurrent_final_decision_only_one_notification(client, login, session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from creditdss.models import Decision
    app = create(client, login)
    registered = register(client, login, app["id"])
    assert registered.status_code == 200
    sc = registered.json()["scoring"]
    h = login("underwriter")
    gate = Barrier(2)
    def decide(_):
        gate.wait(timeout=10)
        return client.post(f"/api/applications/{app['id']}/decision", headers=h,
                           json={"reviewed_scoring_id": sc["id"], "outcome":"reject", "comment":"Решение зафиксировано после проверки документов"})
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(decide, range(2)))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert session.query(Decision).filter_by(application_id=app["id"]).count() == 1
    assert session.query(Notification).filter_by(application_id=app["id"]).count() == 1


def test_expired_consent_stops_retry_and_allows_customer_withdrawal(client, login, session, monkeypatch):
    from creditdss import db
    from creditdss.models import Consent
    from creditdss.services import applications
    calls = []
    def down(subject):
        calls.append(subject)
        raise integration.Unavailable("БКИ временно недоступно")
    monkeypatch.setattr(integration, "demo_bki", down)
    app = create(client, login)
    assert register(client, login, app["id"]).json()["status"] == "collecting"
    assert len(calls) == 1
    with db.session("immediate") as s:
        for c in s.query(Consent).filter_by(application_id=app["id"]):
            c.valid_until = date.today() - timedelta(days=1)
        req = s.query(BkiRequest).filter_by(application_id=app["id"]).one()
        req.next_attempt_at = datetime.now() - timedelta(seconds=1)
        s.commit()
        assert applications.retry_due(s) == 1
        s.commit()
        assert req.status == "failed" and req.next_attempt_at is None
        assert applications.retry_due(s) == 0
    assert len(calls) == 1
    h = login("officer")
    assert client.post(f"/api/applications/{app['id']}/refuse", headers=h,
                       json={"comment":"Клиент завершил обращение"}).status_code == 200
    session.expire_all()
    assert session.get(Application, app["id"]).status == "client_refused"


def test_officer_cannot_read_or_change_another_officer_application(client, login, session):
    from creditdss.models import User
    from creditdss.security import hash_password
    own = create(client, login)
    session.add(User(login="other-officer", full_name="Другой сотрудник", role="credit_officer",
                     password_hash=hash_password("secret1")))
    session.commit()
    h = login("other-officer")
    aid = own["id"]
    cid = own["client"]["id"]
    assert client.get(f"/api/applications/{aid}", headers=h).status_code == 404
    assert client.post(f"/api/applications/{aid}/register", headers=h).status_code == 404
    assert client.get(f"/api/clients/{cid}", headers=h).status_code == 404
    assert not client.get("/api/applications", params={"mine": False}, headers=h).json()["items"]
    assert not client.get("/api/clients", headers=h).json()["items"]
    assert client.get(f"/api/applications/{aid}", headers=login("head")).status_code == 200


def test_idempotent_creation_parallel_retry(client, login, session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    body = application_body()
    headers = {**login("officer"), "Idempotency-Key": "unit-test-retry-key-01"}
    barrier = Barrier(2)

    def send(_):
        barrier.wait(timeout=10)
        return client.post("/api/applications", json=body, headers=headers)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(send, range(2)))
    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json()["id"] == results[1].json()["id"]
    changed = application_body()
    assert client.post("/api/applications", json=changed, headers=headers).status_code == 409


@pytest.mark.parametrize("amount, status", [(500000, "approved"), (500001, "committee")])
def test_authority_limit_inclusive(client, login, amount, status):
    app = create(client, login, application={"amount": 600000, "term_months": 60})
    sc = register(client, login, app["id"]).json()["scoring"]
    assert sc["recommendation"] != "reject"
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": "approve_changed", "amount": amount, "term_months": 60,
                          "rate": sc["rec_rate"], "comment": "Обоснование изменения условий для проверки границы полномочий"})
    assert r.status_code == 200 and r.json()["status"] == status, r.text
