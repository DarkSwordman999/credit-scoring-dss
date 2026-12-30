"""Transactional primary-scoring regression, only controlled technical fixtures."""
import json
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from creditdss import scoring_service
from creditdss.models import Application, CreditReport, ScoringResult
from creditdss.scoring import features
from creditdss.services import scoring_snapshot as ss
from creditdss.config import get_settings
from creditdss.services import integration
from factories import application_body


@pytest.fixture
def complete_sources(monkeypatch):
    def bki(_subject):
        return dict(loans_count=2, active_loans=1, total_debt=50000, monthly_payments=5000,
                    max_dpd=5, current_dpd=5, dpd30_12m=0, inquiries_6m=1,
                    history_months=48, bankruptcy=False, raw={})
    monkeypatch.setattr(integration, "demo_bki", bki)
    monkeypatch.setattr(integration, "demo_abs", lambda _: integration._normalize_abs(
        {"is_client": True, "client_since_months": 30, "salary_project": True, "salary_avg": 120000}))
    monkeypatch.setattr(get_settings(), "scoring_key", "test-scoring")
    return bki


def test_primary_score_sees_uncommitted_sources(client, login, session, monkeypatch, complete_sources):
    headers = login("officer")
    bodies = []
    calls = []
    with TestClient(scoring_service.app) as remote:
        def mock_post(url, **kw):
            bodies.append(kw["json"])
            response = remote.post("/score", json=kw["json"], headers=kw["headers"])
            calls.append(response.status_code)
            return response
        monkeypatch.setattr(httpx, "post", mock_post)
        monkeypatch.setattr(get_settings(), "scoring_url", "http://scoring.test")
        created = client.post("/api/applications", json=application_body(), headers=headers)
        assert created.status_code == 200
        registered = client.post(f"/api/applications/{created.json()['id']}/register", headers=headers)
        assert registered.status_code == 200, registered.text
        result = registered.json()["scoring"]
    assert calls == [200]
    assert result["fallback"] is False
    assert result["recommendation"] == "reject"
    assert result["pd"] is None and "SF04" in [stop["code"] for stop in result["stop_factors"]]
    persisted = session.query(ScoringResult).filter_by(application_id=created.json()["id"]).one()
    f = persisted.features
    assert f["monthly_payments"] == 5000 and f["current_dpd"] == 5
    assert result["pdn"] == pytest.approx((f["new_payment"] + 5000) / 120000, abs=.0001)
    payload = bodies[0]["snapshot"]
    assert set(payload["features"]) == set(features.LABELS)
    assert payload["features"] == f
    assert ss.Snapshot.from_payload(payload).sha256 == bodies[0]["snapshot_sha256"]
    wire = json.dumps(payload, ensure_ascii=False)
    assert not any(key in wire for key in ('"birth_date"', '"passport_number"', '"last_name"', '"raw"', '"reg_address"'))
    assert "Тестов" not in wire and "Иванович" not in wire


def test_snapshot_service_over_real_http(client, login, session, db_url, monkeypatch, complete_sources):
    # Different OS process and independent DB pool; no in-process mock here.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ, CREDITDSS_DATABASE_URL=db_url, CREDITDSS_SCORING_KEY="test-scoring")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "creditdss.scoring_service:app",
                             "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/health", trust_env=False, timeout=.3).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(.05)
        else:
            pytest.fail("scoring subprocess startup failed")
        headers = login("officer")
        monkeypatch.setattr(get_settings(), "scoring_url", url)
        created = client.post("/api/applications", json=application_body(), headers=headers)
        aid = created.json()["id"]
        # The old ID-only contract must not fabricate a score for a draft.
        key = {"X-Service-Key": "test-scoring"}
        assert httpx.post(url + "/score", json={"application_id": aid}, headers=key, trust_env=False).status_code == 422
        reg = client.post(f"/api/applications/{aid}/register", headers=headers)
        assert reg.status_code == 200, reg.text
        score = reg.json()["scoring"]
        assert score["recommendation"] == "reject" and score["pd"] is None and not score["fallback"]
        persisted = session.query(ScoringResult).filter_by(application_id=aid).one()
        assert persisted.features["current_dpd"] == 5
        assert persisted.features["monthly_payments"] == 5000
        # The committed ID-only endpoint must now agree with the snapshot result.
        legacy = httpx.post(url + "/score", json={"application_id": aid}, headers=key, trust_env=False)
        assert legacy.status_code == 200 and legacy.json()["features"] == persisted.features
        assert legacy.json()["recommendation"] == "reject" and legacy.json()["pd"] is None
        # Local and remote engine paths agree on the same controlled values.
        monkeypatch.setattr(get_settings(), "scoring_url", "")
        local = client.post("/api/applications", json=application_body(), headers=headers).json()
        local_reg = client.post(f"/api/applications/{local['id']}/register", headers=headers)
        assert local_reg.status_code == 200
        other = session.query(ScoringResult).filter_by(application_id=local["id"]).one()
        assert other.features == persisted.features and other.pdn == persisted.pdn
        assert other.recommendation == persisted.recommendation and other.pd == persisted.pd
        assert other.policy_snapshot == persisted.policy_snapshot
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_wrong_digest_id_and_version_rejected_without_db_read(client, login, session, monkeypatch, complete_sources):
    h = login("officer")
    app = client.post("/api/applications", json=application_body(), headers=h).json()
    assert client.post(f"/api/applications/{app['id']}/register", headers=h).status_code == 200
    snapshot = ss.capture(session, app["id"])
    payload = snapshot.payload()
    key = {"X-Service-Key": "test-scoring"}
    monkeypatch.setattr(scoring_service, "_evaluate", lambda *_: pytest.fail("snapshot accessed DB"))
    with TestClient(scoring_service.app) as remote:
        body = {"application_id": app["id"], "snapshot": payload, "snapshot_sha256": snapshot.sha256}
        assert remote.post("/score", json=body, headers=key).status_code == 200
        assert remote.post("/score", json={**body, "application_id": app["id"] + 1}, headers=key).status_code == 422
        assert remote.post("/score", json={**body, "snapshot_sha256": "0"*64}, headers=key).status_code == 422
        invalid = {**payload, "version": 2}
        assert remote.post("/score", json={**body, "snapshot": invalid}, headers=key).status_code == 422
        missing = {**payload, "features": {k:v for k,v in payload["features"].items() if k != "current_dpd"}}
        assert remote.post("/score", json={**body, "snapshot": missing}, headers=key).status_code == 422
        assert remote.post("/score", json=body, headers={"X-Service-Key":"wrong"}).status_code == 401


@pytest.mark.parametrize("failure", ["wrong_recommendation", "wrong_version", "wrong_digest", "input_error", "malformed_json", "rate_limited", "network", "http_503"])
def test_remote_response_integrity_and_422_rollback(client, login, session, monkeypatch, complete_sources, failure):
    monkeypatch.setattr(get_settings(), "scoring_url", "http://scoring.invalid")
    with TestClient(scoring_service.app) as remote:
        def mock_post(url, **kw):
            if failure == "input_error":
                return httpx.Response(422)
            if failure == "malformed_json":
                return httpx.Response(200, content=b"not json")
            if failure == "rate_limited":
                return httpx.Response(429)
            if failure == "network":
                raise httpx.ConnectError("technical fixture")
            if failure == "http_503":
                return httpx.Response(503)
            real = remote.post("/score", json=kw["json"], headers=kw["headers"])
            assert real.status_code == 200
            result = real.json()
            if failure == "wrong_recommendation":
                result["recommendation"] = "approve"
            elif failure == "wrong_version":
                result["model_version"] += 1
            else:
                result["snapshot"]["sha256"] = "0"*64
            return httpx.Response(200, json=result, request=httpx.Request("POST", url))
        monkeypatch.setattr(httpx, "post", mock_post)
        headers = login("officer")
        aid = client.post("/api/applications", json=application_body(), headers=headers).json()["id"]
        reg = client.post(f"/api/applications/{aid}/register", headers=headers)
    if failure not in ("network", "http_503"):
        assert reg.status_code == (422 if failure in ("input_error", "rate_limited") else 502)
        assert session.get(Application, aid).status == "draft"
        assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0
        assert session.query(CreditReport).filter_by(application_id=aid).count() == 0
    else:
        assert reg.status_code == 200, reg.text
        score = reg.json()["scoring"]
        assert score["fallback"] and score["recommendation"] == "reject" and score["pd"] is None
        persisted = session.query(ScoringResult).filter_by(application_id=aid).one()
        assert persisted.features["monthly_payments"] == 5000


def test_explicit_not_found_report_is_not_missing(client, login, session, monkeypatch, complete_sources):
    monkeypatch.setattr(integration, "demo_bki", lambda _: None)
    headers = login("officer")
    aid = client.post("/api/applications", json=application_body(), headers=headers).json()["id"]
    response = client.post(f"/api/applications/{aid}/register", headers=headers)
    assert response.status_code == 200, response.text
    report = session.query(CreditReport).filter_by(application_id=aid).one()
    assert report.found is False
    result = session.query(ScoringResult).filter_by(application_id=aid).one()
    assert result.features["bki_found"] is False
