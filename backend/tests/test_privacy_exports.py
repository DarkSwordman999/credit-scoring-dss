"""Role-based exports and masked analyst APIs; generated fixtures only."""
from datetime import date
from io import BytesIO

from openpyxl import load_workbook

from creditdss import audit
from creditdss.models import AuditLog
from factories import application_body


def _xlsx_text(response):
    assert response.status_code == 200
    book = load_workbook(BytesIO(response.content), read_only=True)
    return "\n".join(str(v) for ws in book.worksheets for row in ws.values for v in row if v is not None)


def test_reports_mask_default_head_and_only_explicit_full_is_audited(client, login, session):
    body = application_body(client={"last_name": "PRIVACYFIXTURE"})
    assert client.post("/api/applications", json=body, headers=login("officer")).status_code == 200
    params = {"date_from": date.today().isoformat(), "date_to": date.today().isoformat(), "format": "xlsx"}
    assert "PRIVACYFIXTURE" not in _xlsx_text(client.get("/api/reports/applications", params=params, headers=login("head")))
    assert "PRIVACYFIXTURE" not in _xlsx_text(client.get("/api/reports/applications", params=params, headers=login("analyst")))
    params["full_data"] = True
    assert client.get("/api/reports/applications", params=params, headers=login("analyst")).status_code == 403
    assert "PRIVACYFIXTURE" in _xlsx_text(client.get("/api/reports/applications", params=params, headers=login("head")))
    session.expire_all()
    events = session.query(AuditLog).filter_by(action="Сформирована выгрузка", entity_id="applications").all()
    assert sum(e.changes.get("full_data") is True for e in events) == 1


def test_audit_values_hidden_default_and_explicit_head_export(client, login, session):
    with session.begin_nested():
        audit.log(session, None, "PII fixture", "fixture", "1", {"comment": [None, "PRIVACYFIXTURE"]})
    session.commit()
    assert "PRIVACYFIXTURE" not in _xlsx_text(client.get("/api/audit", params={"xlsx": True}, headers=login("head")))
    assert "PRIVACYFIXTURE" not in _xlsx_text(client.get("/api/audit", params={"xlsx": True}, headers=login("admin")))
    assert client.get("/api/audit", params={"xlsx": True, "full_data": True}, headers=login("admin")).status_code == 403
    assert "PRIVACYFIXTURE" in _xlsx_text(client.get("/api/audit", params={"xlsx": True, "full_data": True}, headers=login("head")))
    assert "PRIVACYFIXTURE" not in client.get("/api/audit", headers=login("head")).text
    session.expire_all()
    events = session.query(AuditLog).filter_by(action="Сформирована выгрузка", entity_id="audit").all()
    assert sum(e.changes.get("full_data") is True for e in events) == 1


def test_analyst_cannot_search_masked_personal_fields(client, login):
    body = application_body(client={"last_name": "PRIVACYFIXTURE", "phone": "+7 999 554-44-44"})
    card = client.post("/api/applications", json=body, headers=login("officer")).json()
    analyst = login("analyst")
    observed = client.get(f"/api/applications/{card['id']}", headers=analyst).json()
    assert observed["client"]["passport_series"] == "****"
    assert observed["client"]["passport_number"] == "******"
    assert observed["client"]["phone"] == "***"
    assert observed["employment"]["employer"] == "***"
    assert "PRIVACYFIXTURE" not in str(observed)
    for endpoint in ("/api/applications", "/api/clients"):
        assert client.get(endpoint, params={"q": "PRIVACYFIXTURE"}, headers=analyst).json()["total"] == 0


def test_withdrawal_request_only_records_pending_and_keeps_history(client, login, session):
    from creditdss.models import Application, Consent, PrivacyWithdrawalRequest
    body = application_body()
    card = client.post("/api/applications", json=body, headers=login("officer")).json()
    app_id = card["id"]
    endpoint = f"/api/applications/{app_id}/privacy-withdrawal-request"
    auth = login("head")
    before = [(c.id, c.kind, c.signed_at, c.valid_until) for c in session.query(Consent).all()]
    assert client.post(endpoint, json={"kind": "pd", "identity_verified": True}, headers=login("analyst")).status_code == 403
    assert client.post(endpoint, json={"kind": "pd"}, headers=auth).status_code == 400
    result = client.post(endpoint, json={"kind": "pd", "identity_verified": True}, headers=auth)
    assert result.status_code == 200 and result.json()["status"] == "pending_review"
    assert client.post(endpoint, json={"kind": "pd", "identity_verified": True}, headers=auth).json()["id"] == result.json()["id"]
    session.expire_all()
    assert session.query(PrivacyWithdrawalRequest).count() == 1
    assert session.get(Application, app_id).status == "draft"
    assert [(c.id, c.kind, c.signed_at, c.valid_until) for c in session.query(Consent).all()] == before
    assert client.get(f"/api/applications/{app_id}", headers=auth).json()["privacy_requests_pending"][0]["kind"] == "pd"


def test_pdf_masks_fixture_name(client, login):
    import shutil
    import subprocess
    import pytest
    tool = shutil.which("pdftotext")
    if tool is None:
        pytest.skip("PDF text extractor not installed")
    body = application_body(client={"last_name": "PRIVACYFIXTURE"})
    assert client.post("/api/applications", json=body, headers=login("officer")).status_code == 200
    params = {"date_from": date.today().isoformat(), "date_to": date.today().isoformat(), "format": "pdf"}
    for full in (False, True):
        response = client.get("/api/reports/applications", params={**params, "full_data": full}, headers=login("head"))
        assert response.status_code == 200
        extracted = subprocess.run([tool, "-", "-"], input=response.content, capture_output=True, check=True).stdout.decode()
        assert ("PRIVACYFIXTURE" in extracted) == full
