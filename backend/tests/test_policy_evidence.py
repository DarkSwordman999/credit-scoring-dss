"""Доказательства выбора правила, сохранности истории и интеграционных контрактов.

Используются только локальные детерминированные тестовые фикстуры, не банковские данные.
"""
import math

import httpx
import ldap3
import pytest
from alembic import command
from sqlalchemy import text

from creditdss import appsettings, db, migrate, security
from creditdss.config import get_settings
from creditdss.models import Application, AuditLog, IntegrationLog, Loan
from creditdss.scoring import engine, features, scorecard
from test_applications import clean_bureau, create, register  # reuse controlled bureau/ABS fixtures
from test_scoring import dossier, MATRIX, SF

PRODUCT = {"base_rate": 19.9, "min_amount": 30000, "max_amount": 3000000, "min_term": 1, "max_term": 120}
# Independent explicit acceptance matrix: low/middle/high PDN.
EXPECTED = {
    "A": [("approve", 1.0, 0), ("approve", 1.0, 1), ("approve_changed", 0.7, 2)],
    "B": [("approve", 1.0, 1), ("approve_changed", 0.85, 2), ("approve_changed", 0.6, 3)],
    "C": [("approve_changed", 0.85, 3), ("approve_changed", 0.7, 4), ("reject", 0.0, 0)],
    "D": [("approve_changed", 0.6, 6), ("reject", 0.0, 0), ("reject", 0.0, 0)],
    "E": [("reject", 0.0, 0)] * 3,
}


@pytest.mark.parametrize("cls,pd", [("A", .01), ("B", .02), ("C", .05), ("D", .10), ("E", .20)])
@pytest.mark.parametrize("band,pdn", [(0, 0.), (0, math.nextafter(.5, 0)), (1, .5),
                                     (1, math.nextafter(.8, 0)), (2, .8), (2, math.nextafter(99., 0))])
def test_every_policy_cell_and_exact_pdn_boundary(cls, pd, band, pdn, monkeypatch):
    feature_values = features.build(dossier())
    feature_values["pdn"] = pdn
    monkeypatch.setattr(features, "build", lambda d: feature_values)
    monkeypatch.setattr(scorecard, "pd_from_score", lambda *args: pd)
    result = engine.evaluate(dossier(), scorecard.default_params(), [], engine.DEFAULT_CLASSES, MATRIX)
    decision, factor, add = EXPECTED[cls][band]
    evidence = result["policy_snapshot"]
    assert evidence["risk_class"] == cls and evidence["pd"] == pd
    assert evidence["basis"] == "matrix" and evidence["pdn"] == pdn
    assert evidence["pd_from"] <= pd and (evidence["pd_to"] is None or pd < evidence["pd_to"])
    rule = evidence["rule"]
    assert (rule["decision"], rule["amount_factor"], rule["rate_add"]) == (decision, factor, add)
    assert rule["pdn_from"] <= pdn < rule["pdn_to"]
    assert result["recommendation"] == evidence["recommendation"] == decision
    if decision == "reject":
        assert result["rec_amount"] is None and result["rec_rate"] is None
    else:
        assert result["rec_amount"] == int((300000 * factor) // 1000) * 1000
        assert result["rec_rate"] == pytest.approx(PRODUCT["base_rate"] + add)


@pytest.mark.parametrize("boundary,lower,higher", [(.02, "A", "B"), (.05, "B", "C"),
                                                   (.10, "C", "D"), (.20, "D", "E")])
def test_pd_threshold_both_sides(boundary, lower, higher):
    assert engine.risk_class(math.nextafter(boundary, 0), engine.DEFAULT_CLASSES) == lower
    assert engine.risk_class(boundary, engine.DEFAULT_CLASSES) == higher


def test_stop_factor_priority_at_point_eight_and_no_match(monkeypatch):
    f = features.build(dossier())
    monkeypatch.setattr(features, "build", lambda d: f)
    f["pdn"] = .8
    exact = engine.evaluate(dossier(), scorecard.default_params(), SF, engine.DEFAULT_CLASSES, MATRIX)
    assert exact["policy_snapshot"]["basis"] == "matrix"
    f["pdn"] = math.nextafter(.8, 1)
    after = engine.evaluate(dossier(), scorecard.default_params(), SF, engine.DEFAULT_CLASSES, MATRIX)
    assert after["policy_snapshot"]["basis"] == "stop_factors"
    assert "SF09" in after["policy_snapshot"]["stop_factor_codes"] and after["pd"] is None
    f["pdn"] = 99
    outside = engine.evaluate(dossier(), scorecard.default_params(), [], engine.DEFAULT_CLASSES, MATRIX)
    assert outside["policy_snapshot"]["basis"] == "no_matching_rule" and outside["recommendation"] == "reject"


def test_api_policy_evidence_does_not_change_with_registry(client, login):
    app = create(client, login)
    path = f"/api/applications/{app['id']}"
    response = register(client, login, app["id"])
    assert response.status_code == 200, response.text
    original = response.json()["scoring"]["policy_snapshot"]
    assert original["basis"] == "matrix"
    rules = [dict(r) for r in MATRIX]
    for r in rules:
        if r["risk_class"] == original["risk_class"]:
            r.update(decision="reject", amount_factor=0, rate_add=0)
    response = client.put("/api/nsi/conditions", json={"rules": rules}, headers=login("analyst"))
    assert response.status_code == 200, response.text
    historical = client.get(path, headers=login("underwriter")).json()
    assert historical["scoring"]["policy_snapshot"] == original
    assert historical["scoring_history"][0]["policy_snapshot"] == original


def test_policy_snapshot_migration_keeps_legacy_values(client, login, db_url, session):
    app = create(client, login)
    assert register(client, login, app["id"]).status_code == 200
    # Exercise migration of the old schema on the isolated fixture only.
    session.close()
    cfg = migrate.alembic_config(db_url)
    db.engine().dispose()
    cfg.attributes["allow_disposable_privacy_events_downgrade"] = True  # ephemeral fixture only
    cfg.attributes["allow_disposable_audit_chain_downgrade"] = True
    command.downgrade(cfg, "0006_audit_chain")
    with db.engine().connect() as conn:
        old = conn.execute(text("SELECT * FROM scoring_results ORDER BY id")).mappings().all()
        assert old and "policy_snapshot" not in old[0]
    db.engine().dispose()
    command.upgrade(cfg, "head")
    with db.engine().connect() as conn:
        new = [dict(row) for row in conn.execute(text("SELECT * FROM scoring_results ORDER BY id")).mappings()]
        assert all(row.pop("policy_snapshot") is None for row in new)
        assert all(row.pop("application_revision_id") is None and row.pop("evaluation_snapshot") is None for row in new)
        assert [dict(row) for row in old] == new
    response = client.get(f"/api/applications/{app['id']}", headers=login("underwriter"))
    assert response.status_code == 200 and response.json()["scoring"]["policy_snapshot"] is None


@pytest.mark.parametrize("failure", ["connect", "invalid"])
def test_scoring_fallback_preserves_evidence_and_logs(client, login, session, monkeypatch, failure):
    monkeypatch.setattr(get_settings(), "scoring_url", "http://scoring-service.invalid")
    monkeypatch.setattr(get_settings(), "scoring_key", "test-scoring")
    def post(url, **kwargs):
        assert url == "http://scoring-service.invalid/score"
        if failure == "connect":
            raise httpx.ConnectError("fixture")
        return httpx.Response(200, json={"result": "not a score"}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    app = create(client, login)
    resp = register(client, login, app["id"])
    if failure == "invalid":
        assert resp.status_code == 502 and session.get(Application, app["id"]).status == "draft"
        assert session.query(IntegrationLog).filter_by(system="scoring", status="error").count() == 0
        return
    assert resp.status_code == 200, resp.text
    card = resp.json()
    assert card["status"] == "review"
    score = card["scoring"]
    assert score["fallback"] is True and score["model_version"] is None
    assert score["policy_snapshot"]["basis"] == "matrix"
    assert session.query(IntegrationLog).filter_by(system="scoring", status="error").count() == 1
    assert session.query(AuditLog).filter_by(entity_id=app["number"]).filter(
        AuditLog.action.contains("резервная методика")).count() == 1


def test_mock_ldap_bind_and_local_role_boundary(client, session, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "ldap_url", "ldap://mock-directory")
    monkeypatch.setattr(settings, "ldap_domain", "BANK")
    real_connection = ldap3.Connection
    calls = []
    def mock_connection(server, user, password):
        calls.append((server.host, user))
        # LDAP mock adapter maps the AD-style bind identity to the fixture DN.
        dn = "cn=officer,dc=bank,dc=test"
        con = real_connection(server, user=dn, password=password, client_strategy=ldap3.MOCK_SYNC)
        con.strategy.add_entry(dn, {"userPassword": "domain-secret", "objectClass": ["person"],
                                    "cn": "officer", "sn": "fixture"})
        return con
    monkeypatch.setattr(ldap3, "Connection", mock_connection)
    r = client.post("/api/auth/token", data={"username": "officer", "password": "domain-secret"})
    assert r.status_code == 200, r.text
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get("/api/auth/me", headers=h).json()["role"] == "credit_officer"
    wrong = client.post("/api/auth/token", data={"username": "officer", "password": "wrong"})
    assert wrong.status_code != 200
    assert calls == [("mock-directory", r"BANK\officer")] * 2


def test_abs_issue_retry_after_lost_response(client, login, session, monkeypatch):
    app = create(client, login)
    path = f"/api/applications/{app['id']}"
    score = register(client, login, app["id"]).json()["scoring"]
    decision = client.post(path + "/decision", headers=login("underwriter"),
                           json={"reviewed_scoring_id": score["id"], "outcome": "approve", "amount": score["rec_amount"],
                                 "term_months": score["rec_term"], "rate": score["rec_rate"]})
    assert decision.status_code == 200 and decision.json()["status"] == "approved"
    monkeypatch.setattr(get_settings(), "integration_allowed_origins", "https://abs.fixture")
    appsettings.set_(session, "abs_mode", "http")
    appsettings.set_(session, "abs_url", "https://abs.fixture")
    session.commit()
    calls, contracts = [], {}
    def post(url, json=None, **kw):
        assert url == "https://abs.fixture/contracts" and not kw["follow_redirects"]
        k = kw["headers"]["Idempotency-Key"]
        calls.append((k, json))
        contract = contracts.setdefault(k, "fixture-contract-1")
        if len(calls) == 1:
            raise httpx.ReadTimeout("response lost after contract creation")
        return httpx.Response(200, json={"contract_number": contract}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    assert client.post(path + "/issue", headers=login("officer")).status_code == 503
    assert session.query(Loan).filter_by(application_id=app["id"]).count() == 0
    assert client.get(path, headers=login("officer")).json()["status"] == "approved"
    second = client.post(path + "/issue", headers=login("officer"))
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "issued"
    assert client.post(path + "/issue", headers=login("officer")).status_code == 409
    assert len(contracts) == 1 and len(calls) == 2 and calls[0] == calls[1]
    assert session.query(Loan).filter_by(application_id=app["id"]).count() == 1


def test_legacy_conflict_banner_and_resolution_via_permitted_workflow(client, login, db_url):
    from sqlalchemy import insert, select
    from factories import application_body
    h = login("officer")
    body = application_body()
    original = client.post("/api/applications", json=body, headers=h)
    assert original.status_code == 200
    a = original.json()
    cfg = migrate.alembic_config(db_url)
    db.engine().dispose()
    # Disposable test database only: preserve the deployed audit downgrade guard.
    cfg.attributes["allow_disposable_audit_chain_downgrade"] = True
    command.downgrade(cfg, "0001")
    with db.engine().begin() as conn:
        old = conn.execute(select(Application.__table__).where(Application.id == a["id"])).mappings().one()
        clone = dict(old)
        clone.pop("id")
        clone["number"] = old["number"].rsplit("-", 1)[0] + "-000900"
        b_id = conn.execute(insert(Application).values(**clone).returning(Application.id)).scalar_one()
    db.engine().dispose()
    command.upgrade(cfg, "head")
    path_a, path_b = f"/api/applications/{a['id']}", f"/api/applications/{b_id}"
    assert client.get(path_a, headers=h).json()["legacy_active_conflict"] is True
    assert client.get(path_b, headers=h).json()["legacy_active_conflict"] is True
    assert client.post("/api/applications", json=body, headers=h).status_code == 409
    # Fixture only: permitted closing of unfinished drafts, not an automated credit rejection.
    assert client.post(path_a + "/refuse", json={"comment": "Тест: черновик закрыт"}, headers=h).status_code == 200
    assert client.get(path_b, headers=h).json()["legacy_active_conflict"] is False
    assert client.post("/api/applications", json=body, headers=h).status_code == 409
    assert client.post(path_b + "/refuse", json={"comment": "Тест: черновик закрыт"}, headers=h).status_code == 200
    assert client.post("/api/applications", json=body, headers=h).status_code == 200
    assert client.get(path_a, headers=h).json()["status"] == "client_refused"
    assert client.get(path_b, headers=h).json()["status"] == "client_refused"
