"""Durable opt-in scoring jobs. Disposable fixtures; no ML/business validation."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.exc import DBAPIError

from creditdss import db, scheduler
from creditdss.config import get_settings
from creditdss.models import Application, Notification, ScoringJob, ScoringResult
from creditdss.services import history, scoring_client, scoring_jobs, scoring_snapshot as ss
from test_applications import clean_bureau, create, register


@pytest.fixture
def deferred(monkeypatch, clean_bureau):
    settings = get_settings()
    monkeypatch.setattr(settings, "scoring_deferred_enabled", True)
    monkeypatch.setattr(settings, "scoring_url", "http://scoring.invalid")
    monkeypatch.setattr(settings, "scoring_key", "test-scoring")
    return settings


def enqueue(client, login):
    app = create(client, login)
    r = register(client, login, app["id"])
    assert r.status_code == 200 and r.json()["status"] == "scoring", r.text
    assert r.json()["scoring"] is None and r.json()["scoring_job"]["state"] == "queued"
    return app["id"]


def _reply(url, **kw):
    snap = ss.Snapshot.from_payload(kw["json"]["snapshot"])
    return httpx.Response(200, json=ss.response(snap), request=httpx.Request("POST", url))


def _job(session, aid):
    session.expire_all()
    return session.query(ScoringJob).filter_by(application_id=aid).one()


def test_deferred_real_http_process_and_exact_revision(client, login, session, db_url, monkeypatch, deferred):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ, CREDITDSS_DATABASE_URL=db_url, CREDITDSS_SCORING_KEY="test-scoring",
               CREDITDSS_SCORING_DEFERRED_ENABLED="false")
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
        monkeypatch.setattr(deferred, "scoring_url", url)
        aid = enqueue(client, login)
        original = _job(session, aid)
        digest, revision = original.snapshot_sha256, original.application_revision_id
        assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0
        # While scoring no human decision may consume an absent/stale score.
        r = client.post(f"/api/applications/{aid}/decision", headers=login("underwriter"),
                        json={"outcome":"reject"})
        assert r.status_code in (409, 422)
        scheduler.job_scoring()
        job = _job(session, aid)
        sr = session.query(ScoringResult).filter_by(application_id=aid).one()
        assert job.state == "done" and job.result_id == sr.id
        assert job.attempts == 1 and job.lease_token is None
        assert sr.application_revision_id == revision and sr.evaluation_snapshot["input_sha256"] == digest
        assert sr.features["monthly_payments"] == 5000 and sr.fallback is False
        assert session.get(Application, aid).status == "review"
        assert scheduler.job_scoring() is None
        assert session.query(ScoringResult).filter_by(application_id=aid).count() == 1
        assert session.query(Notification).filter_by(application_id=aid).count() == 0
        assert client.get("/api/data/tables/scoring_jobs", headers=login("head")).status_code == 404
        card = client.get(f"/api/applications/{aid}", headers=login("head")).json()
        assert card["scoring_job"]["state"] == "done"
        assert "snapshot_json" not in str(card["scoring_job"])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_two_workers_and_unrelated_write_during_http(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    operation = _job(session, aid).operation_id
    started, release = threading.Event(), threading.Event()
    calls = []

    def delayed(url, **kw):
        calls.append(kw["headers"]["Idempotency-Key"])
        started.set()
        assert release.wait(10)
        return _reply(url, **kw)

    monkeypatch.setattr(httpx, "post", delayed)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(scoring_jobs.process_one)
        try:
            assert started.wait(5)
            # If worker still held a DB write lock around network I/O this
            # independent API mutation on SQLite would block until release.
            other = pool.submit(create, client, login)
            assert other.result(timeout=5)["id"] != aid
            second = pool.submit(scoring_jobs.process_one)
            assert second.result(timeout=5) is False
        finally:
            release.set()
        assert first.result(timeout=10) is True
    assert calls == [operation]
    assert _job(session, aid).state == "done"
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 1


def test_lost_response_restart_and_late_result_fenced(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    now = [datetime.now() + timedelta(seconds=1)]
    monkeypatch.setattr(scoring_jobs, "_now", lambda: now[0])
    calls = []
    def post(url, **kw):
        calls.append(kw["headers"]["Idempotency-Key"])
        return _reply(url, **kw)
    monkeypatch.setattr(httpx, "post", post)
    old = scoring_jobs.claim()
    assert old is not None
    outcome = scoring_client.score_snapshot(old.snapshot, route=old.route, operation_id=old.operation_id)
    # Simulate the worker dying after a valid response, before DB completion.
    assert scoring_jobs.claim() is None
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0
    now[0] = _job(session, aid).lease_until + timedelta(seconds=1)
    scheduler.job_scoring()  # a fresh worker reclaims expired durable lease
    assert _job(session, aid).state == "done" and _job(session, aid).attempts == 2
    assert calls == [old.operation_id, old.operation_id]
    assert scoring_jobs.complete(old, outcome) is False
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 1


def test_timeout_uses_exact_snapshot_marked_fallback_only_once(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    digest = _job(session, aid).snapshot_sha256
    monkeypatch.setattr(httpx, "post", lambda *a, **k: (_ for _ in ()).throw(httpx.ReadTimeout("fixture")))
    assert scoring_jobs.process_one() is True
    job = _job(session, aid)
    sr = session.query(ScoringResult).filter_by(application_id=aid).one()
    assert job.state == "done" and sr.fallback and sr.model_id is None
    assert sr.features["monthly_payments"] == 5000
    assert sr.evaluation_snapshot["input_sha256"] == digest
    assert scoring_jobs.process_one() is False
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 1


def test_failed_protocol_manual_requeues_same_job(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    original = _job(session, aid)
    op_id, digest = original.operation_id, original.snapshot_sha256
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json={"wrong": "result"}))
    assert scoring_jobs.process_one()
    failed = _job(session, aid)
    assert failed.state == "failed" and failed.failure_code == "response_invalid"
    assert session.get(Application, aid).status == "collecting"
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0
    # The explicit officer action may retry after service repair; no recapture.
    response = client.post(f"/api/applications/{aid}/collect", headers=login("officer"))
    assert response.status_code == 200 and response.json()["status"] == "scoring"
    pending = _job(session, aid)
    assert pending.state == "queued" and pending.operation_id == op_id and pending.snapshot_sha256 == digest
    monkeypatch.setattr(httpx, "post", _reply)
    scheduler.job_scoring()
    assert _job(session, aid).state == "done" and _job(session, aid).attempts == 2
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 1


def test_late_old_result_cancelled_and_no_notification(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    monkeypatch.setattr(httpx, "post", _reply)
    work = scoring_jobs.claim()
    outcome = scoring_client.score_snapshot(work.snapshot, route=work.route, operation_id=work.operation_id)
    response = client.post(f"/api/applications/{aid}/refuse", headers=login("officer"), json={"comment":""})
    assert response.status_code == 200 and response.json()["status"] == "client_refused"
    assert _job(session, aid).state == "cancelled"
    assert scoring_jobs.complete(work, outcome) is False
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0
    assert session.query(Notification).filter_by(application_id=aid).count() == 0


def test_stale_reviewed_revision_cannot_be_scored(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    monkeypatch.setattr(httpx, "post", _reply)
    work = scoring_jobs.claim()
    outcome = scoring_client.score_snapshot(work.snapshot, route=work.route, operation_id=work.operation_id)
    # Simulate a competing maintenance/revision change in the disposable DB.
    with db.session("immediate") as s:
        app = s.query(Application).filter_by(id=aid).with_for_update().one()
        history.capture_revision(s, app, None, "review_refresh")
        s.commit()
    assert not scoring_jobs.complete(work, outcome)
    job = _job(session, aid)
    assert job.state == "failed" and job.failure_code == "stale_revision"
    assert session.get(Application, aid).status == "collecting"
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0


def test_repeated_worker_crashes_bounded_and_manual(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    now = [datetime.now() + timedelta(seconds=1)]
    monkeypatch.setattr(scoring_jobs, "_now", lambda: now[0])
    for _ in range(scoring_jobs.ATTEMPTS):
        assert scoring_jobs.claim() is not None
        now[0] = _job(session, aid).lease_until + timedelta(seconds=1)
    assert scoring_jobs.claim() is None
    job = _job(session, aid)
    assert job.state == "failed" and job.failure_code == "lease_exhausted"
    assert job.attempts == scoring_jobs.ATTEMPTS
    assert session.get(Application, aid).status == "collecting"
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0


def test_queue_capacity_and_immutable_payload(client, login, session, monkeypatch, deferred):
    monkeypatch.setattr(deferred, "scoring_job_max_pending", 1)
    aid = enqueue(client, login)
    second = create(client, login)
    r = register(client, login, second["id"])
    assert r.status_code == 429
    assert session.get(Application, second["id"]).status == "draft"
    assert session.query(ScoringJob).count() == 1
    job = _job(session, aid)
    with pytest.raises(DBAPIError), db.engine().begin() as con:
        con.execute(update(ScoringJob).where(ScoringJob.id == job.id).values(snapshot_json="{}"))
    assert _job(session, aid).snapshot_sha256 == job.snapshot_sha256


def test_rescore_old_history_not_actionable_while_pending(client, login, session, monkeypatch, deferred):
    monkeypatch.setattr(deferred, "scoring_deferred_enabled", False)
    monkeypatch.setattr(deferred, "scoring_url", "")
    aid = create(client, login)["id"]
    assert register(client, login, aid).json()["status"] == "review"
    old = session.query(ScoringResult).filter_by(application_id=aid).one()
    old_id, old_pd, old_features = old.id, old.pd, dict(old.features)
    monkeypatch.setattr(deferred, "scoring_deferred_enabled", True)
    monkeypatch.setattr(deferred, "scoring_url", "http://scoring.invalid")
    r = client.post(f"/api/applications/{aid}/rescore", headers=login("underwriter"))
    assert r.status_code == 200 and r.json()["status"] == "scoring"
    assert "decide" not in r.json()["actions"]
    denied = client.post(f"/api/applications/{aid}/decision", headers=login("underwriter"),
                         json={"outcome":"reject", "reviewed_scoring_id":old_id})
    assert denied.status_code == 409
    assert _job(session, aid).prior_result_id == old_id
    monkeypatch.setattr(httpx, "post", _reply)
    scheduler.job_scoring()
    results = session.query(ScoringResult).filter_by(application_id=aid).order_by(ScoringResult.id).all()
    assert len(results) == 2 and results[0].id == old_id and results[0].pd == old_pd
    assert results[0].features == old_features
    assert results[1].application_revision_id == results[0].application_revision_id
    assert _job(session, aid).result_id == results[1].id


def test_route_change_requires_manual_retry_and_disable_drains(client, login, session, monkeypatch, deferred):
    aid = enqueue(client, login)
    old = _job(session, aid)
    key, digest = old.operation_id, old.snapshot_sha256
    monkeypatch.setattr(deferred, "scoring_key", "repaired-key")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("changed route sent without manual retry"))
    assert scoring_jobs.claim() is None
    assert _job(session, aid).failure_code == "route_changed"
    response = client.post(f"/api/applications/{aid}/collect", headers=login("officer"))
    assert response.status_code == 200 and response.json()["status"] == "scoring"
    assert _job(session, aid).operation_id == key and _job(session, aid).snapshot_sha256 == digest
    monkeypatch.setattr(deferred, "scoring_deferred_enabled", False)
    monkeypatch.setattr(httpx, "post", _reply)
    scheduler.job_scoring()  # disabling enqueues drains existing jobs
    assert _job(session, aid).state == "done"


def test_consent_expiry_during_worker_blocks_completion(client, login, session, monkeypatch, deferred):
    from creditdss.models import Consent
    aid = enqueue(client, login)
    monkeypatch.setattr(httpx, "post", _reply)
    work = scoring_jobs.claim()
    outcome = scoring_client.score_snapshot(work.snapshot, route=work.route, operation_id=work.operation_id)
    with db.session("immediate") as s:
        consent = s.query(Consent).filter_by(application_id=aid, kind="pd").one()
        consent.signed_at = consent.valid_until - timedelta(days=200)
        consent.valid_until = datetime.today().date() - timedelta(days=1)
        s.commit()
    assert not scoring_jobs.complete(work, outcome)
    assert _job(session, aid).failure_code == "consent_expired"
    assert session.query(ScoringResult).filter_by(application_id=aid).count() == 0


def test_job_migration_preserves_existing_historical_evidence(client, login, session, db_url, monkeypatch, deferred):
    from alembic import command
    from creditdss import migrate
    from creditdss.audit_chain import verify

    monkeypatch.setattr(deferred, "scoring_deferred_enabled", False)
    monkeypatch.setattr(deferred, "scoring_url", "")
    aid = create(client, login)["id"]
    assert register(client, login, aid).status_code == 200
    sr = session.query(ScoringResult).filter_by(application_id=aid).one()
    saved = (sr.id, sr.application_revision_id, sr.features, sr.evaluation_snapshot)
    with db.engine().connect() as con:
        anchor = verify(con)
        assert anchor["valid"]
    session.close()
    db.engine().dispose()
    cfg = migrate.alembic_config(db_url)
    cfg.attributes["allow_disposable_audit_chain_downgrade"] = True
    command.downgrade(cfg, "0008_application_history")
    command.upgrade(cfg, "head")
    db.configure(db_url)
    with db.session() as s:
        sr = s.query(ScoringResult).filter_by(application_id=aid).one()
        assert (sr.id, sr.application_revision_id, sr.features, sr.evaluation_snapshot) == saved
        assert s.query(ScoringJob).count() == 0
    with db.engine().connect() as con:
        assert verify(con, anchor_count=anchor["chained_count"], anchor_sha256=anchor["head_sha256"])["valid"]
