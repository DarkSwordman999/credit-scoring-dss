"""API contracts for safe events, explicit outcome and notification evidence."""
from datetime import date, timedelta

import httpx
import pytest

from creditdss import audit
from creditdss.config import get_settings
from creditdss.models import Application, AuditLog, Decision, IntegrationLog, Notification, ScoringResult
from creditdss.services import xlsx
from test_applications import clean_bureau, create, register

SENTINEL = "PRIVATE-NAME +7 999 111-22-33 secret@example.invalid"


def test_legacy_integration_text_never_disclosed(client, login, session):
    session.add(IntegrationLog(system="notify", direction="out", status="ok", message=SENTINEL))
    session.commit()
    for role in ("admin", "analyst"):
        r = client.get("/api/integration-log", headers=login(role))
        assert r.status_code == 200 and SENTINEL not in r.text
    for role in ("head", "admin", "analyst"):
        r = client.get("/api/data/tables/integration_log", headers=login(role))
        assert SENTINEL not in r.text
    assert session.query(IntegrationLog).filter_by(message=SENTINEL).count() == 1


def test_bad_scoring_config_never_transmits_or_falls_back(client, login, session, monkeypatch, clean_bureau):
    monkeypatch.setattr(get_settings(), "scoring_url", "http://scoring.invalid")
    monkeypatch.setattr(get_settings(), "scoring_key", "")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("unkeyed snapshot transmitted"))
    app = create(client, login)
    r = register(client, login, app["id"])
    assert r.status_code == 503
    assert session.query(ScoringResult).filter_by(application_id=app["id"]).count() == 0
    assert session.get(Application, app["id"]).status == "draft"


def test_refusal_code_and_notification_are_explicit(client, login, session, clean_bureau):
    app = create(client, login)
    registered = register(client, login, app["id"])
    assert registered.status_code == 200
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": registered.json()["scoring"]["id"], "outcome": "reject", "comment": SENTINEL,
                          "refusal_reason_code": "insufficient_verification"})
    assert r.status_code == 200
    assert r.json()["decisions"][-1]["refusal_reason_code"] == "insufficient_verification"
    n = session.query(Notification).filter_by(application_id=app["id"]).one()
    assert n.status == "simulated" and SENTINEL not in n.text
    assert "подтвердить" in n.text.lower()
    assert SENTINEL not in r.json()["refusal_reasons"]


def test_export_failure_logged_as_failure_not_generated(client, login, session, clean_bureau, monkeypatch):
    create(client, login)
    monkeypatch.setattr(xlsx, "build_tables", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SENTINEL)))
    r = client.get("/api/reports/applications", headers=login("head"),
                   params={"date_from": date.today().isoformat(), "date_to": date.today().isoformat(), "format":"xlsx"})
    assert r.status_code == 500 and SENTINEL not in r.text
    events = session.query(AuditLog).filter_by(entity="report", entity_id="applications").order_by(AuditLog.id).all()
    assert [x.action for x in events] == ["Запрошена выгрузка", "Ошибка формирования выгрузки"]
    assert events[0].changes["correlation_id"] == events[1].changes["correlation_id"]
    assert SENTINEL not in str(events[1].changes)


def test_successful_export_correlated_and_head_explicit_only(client, login, session, clean_bureau):
    create(client, login)
    params = {"date_from": date.today().isoformat(), "date_to": date.today().isoformat(),
              "format": "xlsx", "full_data": True}
    assert client.get("/api/reports/applications", params=params, headers=login("analyst")).status_code == 403
    r = client.get("/api/reports/applications", params=params, headers=login("head"))
    assert r.status_code == 200
    assert r.headers["X-Export-ID"] == r.headers["X-Request-ID"]
    events = session.query(AuditLog).filter_by(entity="report", entity_id="applications").order_by(AuditLog.id).all()
    assert [e.action for e in events] == ["Запрошена выгрузка", "Сформирована выгрузка"]
    assert {e.changes["correlation_id"] for e in events} == {r.headers["X-Export-ID"]}
    assert all(e.changes["full_data"] for e in events)


def test_raw_table_cannot_bypass_full_audit_and_history_is_unchanged(client, login, session):
    from creditdss.audit_chain import verify
    audit.log(session, None, "Историческое событие", "fixture", "1", {"comment": SENTINEL})
    session.commit()
    with session.get_bind().connect() as con:
        before = verify(con)
        assert before["valid"]
    for role in ("head", "admin", "analyst"):
        auth = login(role)
        assert SENTINEL not in client.get("/api/data/tables/audit_log", headers=auth).text
        assert client.get("/api/data/tables/audit_log", params={"column": "changes", "value": SENTINEL}, headers=auth).status_code == 400
    assert SENTINEL not in client.get("/api/audit", headers=login("head")).text
    assert client.get("/api/audit", params={"full_data": True}, headers=login("admin")).status_code == 403
    explicit = client.get("/api/audit", params={"full_data": True}, headers=login("head"))
    assert explicit.status_code == 200 and SENTINEL in explicit.text
    row = session.query(AuditLog).filter_by(action="Историческое событие").one()
    assert row.changes == {"comment": SENTINEL}
    with session.get_bind().connect() as con:
        assert verify(con, anchor_count=before["chained_count"], anchor_sha256=before["head_sha256"])["valid"]


def test_new_events_are_whitelisted_and_role_restricted(client, login, session, clean_bureau, monkeypatch):
    from creditdss.services import integration
    monkeypatch.setattr(integration, "demo_bki", lambda *_: (_ for _ in ()).throw(integration.Unavailable(SENTINEL)))
    app = create(client, login)
    r = register(client, login, app["id"])
    assert r.status_code == 200 and r.json()["status"] == "collecting"
    events = session.query(IntegrationLog).all()
    assert {"bki.unavailable", "abs.profile_received"} <= {e.event_code for e in events}
    assert all(SENTINEL not in e.message and app["number"] not in e.message for e in events)
    assert {e.correlation_id for e in events} == {r.headers["X-Request-ID"]}
    for role in ("officer", "underwriter", "head"):
        assert client.get("/api/integration-log", headers=login(role)).status_code == 403
    for role in ("admin", "analyst"):
        r = client.get("/api/integration-log", headers=login(role))
        assert r.status_code == 200 and all(e["correlation_id"] for e in r.json())
        assert SENTINEL not in r.text
        assert client.get("/api/integration-log", params={"system": SENTINEL}, headers=login(role)).status_code == 422
    assert SENTINEL not in str(r.json())


def test_notification_legacy_status_and_refusal_model_factors_not_client_reason(client, login, session, clean_bureau):
    app = create(client, login, client={"birth_date": (date.today() - timedelta(days=19 * 366)).isoformat()})
    aid = app["id"]
    session.add(Notification(application_id=aid, channel="sms", recipient=SENTINEL, text=SENTINEL, status="sent"))
    session.commit()
    for role in ("head", "analyst", "officer"):
        r = client.get(f"/api/applications/{aid}", headers=login(role))
        n = r.json()["notifications"][0]
        assert n["status"] == "legacy_unknown" and SENTINEL not in str(n)
    for role in ("head", "admin", "analyst"):
        r = client.get("/api/data/tables/notifications", headers=login(role))
        assert SENTINEL not in r.text and r.json()["items"][0]["status"] == "legacy_unknown"
    assert register(client, login, aid).status_code == 200
    sr = session.query(ScoringResult).filter_by(application_id=aid).one()
    assert sr.stop_factors and sr.stop_factors[0]["code"] == "SF01"
    r = client.post(f"/api/applications/{aid}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": sr.id, "outcome":"reject", "comment":SENTINEL})
    assert r.status_code == 200 and r.json()["decisions"][-1]["refusal_reason_code"] == "not_disclosed"
    sent = session.query(Notification).filter_by(application_id=aid, status="simulated").one()
    assert SENTINEL not in sent.text and "не раскрывается" in sent.text and "возраст" not in sent.text.lower()
    assert SENTINEL not in str(r.json()["refusal_reasons"])
    assert "не раскрывается" in " ".join(r.json()["refusal_reasons"])


def test_privacy_migration_keeps_legacy_source_and_chain(client, login, session, db_url):
    from alembic import command
    from creditdss import db, migrate
    from creditdss.audit_chain import verify
    from creditdss.models import User

    aid = create(client, login)["id"]
    employee = session.query(User).filter_by(login="underwriter").one()
    session.add(Decision(application_id=aid, user_id=employee.id, stage="underwriter",
                         outcome="reject", recommendation="approve", comment=SENTINEL))
    session.add(Notification(application_id=aid, channel="sms", recipient=SENTINEL,
                             text=SENTINEL, status="sent"))
    session.add(IntegrationLog(system="notify", direction="out", status="ok", message=SENTINEL))
    audit.log(session, employee, "Историческое событие для миграции", "fixture", "1",
              {"comment": SENTINEL})
    session.commit()
    with db.engine().connect() as con:
        anchor = verify(con)
        assert anchor["valid"]
    session.close()
    db.engine().dispose()
    cfg = migrate.alembic_config(db_url)
    cfg.attributes["allow_disposable_privacy_events_downgrade"] = True
    cfg.attributes["allow_disposable_audit_chain_downgrade"] = True
    command.downgrade(cfg, "0006_policy_snapshot")
    command.upgrade(cfg, "head")
    db.engine().dispose()
    db.configure(db_url)
    with db.session() as s:
        decision = s.query(Decision).filter_by(application_id=aid).one()
        n = s.query(Notification).filter_by(application_id=aid).one()
        old = s.query(IntegrationLog).filter_by(message=SENTINEL).one()
        assert decision.comment == SENTINEL and decision.refusal_reason_code is None
        assert n.text == SENTINEL and n.recipient == SENTINEL and n.status == "sent"
        assert old.event_code is None and old.correlation_id is None
    with db.engine().connect() as con:
        assert verify(con, anchor_count=anchor["chained_count"], anchor_sha256=anchor["head_sha256"])["valid"]


def test_remote_key_misconfiguration_not_mistaken_for_outage(client, login, session, monkeypatch, clean_bureau):
    from fastapi.testclient import TestClient
    from creditdss import scoring_service

    settings = get_settings()
    monkeypatch.setattr(settings, "scoring_url", "http://scoring.invalid")
    monkeypatch.setattr(settings, "scoring_key", "test-key")
    with TestClient(scoring_service.app) as remote:
        def mock_post(url, **kw):
            # Two deployment configurations: API has key, scorer has none.
            with monkeypatch.context() as remote_env:
                remote_env.setattr(settings, "scoring_key", "")
                result = remote.post("/score", json=kw["json"], headers=kw["headers"])
                assert result.status_code == 403
                return result
        monkeypatch.setattr(httpx, "post", mock_post)
        aid = create(client, login)["id"]
        result = register(client, login, aid)
    assert result.status_code == 503
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0
    assert session.get(Application, aid).status == "draft"
