"""Opt-in durable snapshot scoring. No database session spans external HTTP."""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import hashlib
import hmac
import json
import math
from uuid import uuid4

from sqlalchemy import and_, or_, text

from .. import audit, db as dbm
from ..config import get_settings
from ..errors import Conflict, DomainError
from ..models import Application, Consent, ScoringJob, ScoringResult, User
from ..operational_logging import emit
from . import history, scoring_client, scoring_snapshot as ss

ATTEMPTS = 3
CLAIM_SCAN = 8
WORK_LIMIT = 4


def _now():
    # Project timestamps are naive local datetime; compare within this DB/timezone.
    return datetime.now()


def should_defer():
    s = get_settings()
    return s.scoring_deferred_enabled and bool(s.scoring_url)


def _valid_route(route):
    return bool(route.url and route.key and math.isfinite(route.timeout) and 0 < route.timeout <= 120)


def _check_capacity(db):
    # Call only after flushing the request audit event: consistent lock order
    # (application → audit head → capacity). PostgreSQL serializes additions,
    # SQLite already holds BEGIN IMMEDIATE. Claims/completions don't increase
    # the number of active jobs and do not acquire this advisory lock.
    db.flush()
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(174932, 2)"))
    if db.query(ScoringJob).filter(ScoringJob.state.in_(("queued", "running"))).count() >= get_settings().scoring_job_max_pending:
        raise DomainError("Очередь скоринга заполнена; повторите позже", 429)


def _route_mac(route):
    # Credentials/URL are not duplicated into the queue. Include timeout to
    # fence configuration changes as well; only explicit manual retry may rebind.
    return hmac.new(get_settings().token_secret.encode(),
                    b"creditdss:scoring-route:v1:" + ss.canonical([route.url, route.key, route.timeout]),
                    hashlib.sha256).hexdigest()


def _last_result_id(db, app_id):
    return db.query(ScoringResult.id).filter_by(application_id=app_id).order_by(
        ScoringResult.id.desc()).limit(1).scalar()


def _matches(db, app, job):
    rev = history.registered_revision(db, app)
    return (rev is not None and rev.id == job.application_revision_id
            and _last_result_id(db, app.id) == job.prior_result_id)


def _valid_consents(db, app):
    today = date.today()
    active = {r.kind for r in db.query(Consent).filter_by(application_id=app.id).all()
              if r.signed_at <= today <= r.valid_until}
    return {"pd", "bki"}.issubset(active)


def enqueue(db, app, revision, user):
    """Called under the application's existing write lock, before API commit."""
    current = db.query(ScoringJob).filter(ScoringJob.application_id == app.id,
                                          ScoringJob.state.in_(("queued", "running"))).first()
    if current:
        if current.application_revision_id != revision.id:
            raise Conflict("Уже выполняется оценка другой ревизии")
        app.status = "scoring"
        return current
    route = scoring_client.transport()
    if not _valid_route(route):
        raise DomainError("Оценка недоступна: ошибка конфигурации сервиса скоринга", 503)
    snapshot = ss.capture(db, app.id)
    prior = _last_result_id(db, app.id)
    op_id = hashlib.sha256(ss.canonical(["scoring-job-v1", app.id, revision.id, prior, snapshot.sha256])).hexdigest()
    existing = db.query(ScoringJob).filter_by(operation_id=op_id).first()
    if existing is not None:
        raise Conflict("Для этой оценки уже существует задача; требуется проверка её результата")
    prev = app.status
    app.status = "scoring"
    audit.log(db, user, "Оценка поставлена в очередь", "application", app.number,
              {"статус": [prev, "scoring"]})
    _check_capacity(db)
    job = ScoringJob(application_id=app.id, application_revision_id=revision.id,
                     prior_result_id=prior, requested_by=user.id if user else None,
                     operation_id=op_id, snapshot_json=snapshot.data.decode("utf-8"),
                     snapshot_sha256=snapshot.sha256, route_mac=_route_mac(route),
                     state="queued", attempts=0, attempt_limit=ATTEMPTS, available_at=_now())
    db.add(job)
    db.flush()
    return job


def retry_failed(db, app, user):
    """Explicit manual collect action; retry same immutable snapshot and key."""
    job = (db.query(ScoringJob).filter_by(application_id=app.id, state="failed")
           .order_by(ScoringJob.id.desc()).with_for_update().first())
    if job is None:
        return False
    if not _matches(db, app, job) or not _valid_consents(db, app):
        raise Conflict("Ревизия, оценка или согласия изменились; требуется ручная сверка")
    route = scoring_client.transport()
    if not _valid_route(route):
        raise DomainError("Оценка недоступна: ошибка конфигурации сервиса скоринга", 503)
    # Explicit manual retry allows a repaired service configuration, never a
    # modified feature vector, policy, model or reviewed application revision.
    audit.log(db, user, "Оценка повторно поставлена в очередь", "application", app.number)
    _check_capacity(db)
    job.route_mac = _route_mac(route)
    job.attempt_limit = job.attempts + ATTEMPTS
    job.state, job.failure_code = "queued", None
    job.available_at, job.lease_token, job.lease_until = _now(), None, None
    app.status = "scoring"
    return True


def cancel(db, app):
    """Caller owns app lock. Cancel in-flight work before normal refusal."""
    states = ("queued", "running") if app.status == "scoring" else ("failed",) if app.status == "collecting" else ()
    if not states:
        return False
    job = (db.query(ScoringJob).filter(ScoringJob.application_id == app.id,
                                        ScoringJob.state.in_(states))
           .order_by(ScoringJob.id.desc()).with_for_update().first())
    if job is None:
        return False
    job.state, job.lease_token, job.lease_until = "cancelled", None, None
    return True


def _fail(db, app, job, code):
    job.state, job.failure_code = "failed", code
    job.lease_until, job.lease_token = None, None
    if app.status == "scoring":
        app.status = "collecting"  # manual retry/closure, never actionable old score
    audit.log(db, None, "Оценка требует ручной проверки", "application", app.number,
              {"код": code})


def _due(job, now):
    return (job.state == "queued" and job.available_at <= now) or (
        job.state == "running" and job.lease_until is not None and job.lease_until <= now)


@dataclass(frozen=True)
class Claim:
    job_id: int
    application_id: int
    token: str = field(repr=False)
    operation_id: str
    snapshot: ss.Snapshot = field(repr=False)
    route: scoring_client.Transport = field(repr=False)


def claim():
    now = _now()
    with dbm.session("immediate") as db:
        candidates = (db.query(ScoringJob.id, ScoringJob.application_id)
                      .filter(or_(and_(ScoringJob.state == "queued", ScoringJob.available_at <= now),
                                  and_(ScoringJob.state == "running", ScoringJob.lease_until <= now)))
                      .order_by(ScoringJob.id).limit(CLAIM_SCAN).all())
        for job_id, app_id in candidates:
            # Consistent lock order across API, cancellation, claim and completion.
            app = (db.query(Application).filter_by(id=app_id)
                   .with_for_update(skip_locked=True).first())
            if app is None:
                continue
            job = db.query(ScoringJob).filter_by(id=job_id).populate_existing().with_for_update().one()
            if not _due(job, now):
                continue
            if app.status != "scoring" or not _matches(db, app, job):
                if app.status == "scoring":
                    _fail(db, app, job, "stale_revision")
                else:
                    job.state, job.failure_code = "cancelled", "stale_state"
                    job.lease_token, job.lease_until = None, None
                db.commit()
                return None
            if job.attempts >= job.attempt_limit:
                _fail(db, app, job, "lease_exhausted")
                db.commit()
                return None
            if not _valid_consents(db, app):
                _fail(db, app, job, "consent_expired")
                db.commit()
                return None
            route = scoring_client.transport()
            if (not _valid_route(route)
                    or not hmac.compare_digest(job.route_mac, _route_mac(route))):
                _fail(db, app, job, "route_changed")
                db.commit()
                return None
            try:
                snapshot = ss.Snapshot.from_payload(json.loads(job.snapshot_json))
                if (snapshot.sha256 != job.snapshot_sha256
                        or snapshot.payload()["application_id"] != app.id):
                    raise ValueError("invalid snapshot")
            except (DomainError, ValueError, TypeError):
                _fail(db, app, job, "invalid_snapshot")
                db.commit()
                return None
            token = uuid4().hex
            job.attempts += 1
            job.state, job.lease_token = "running", token
            # A late response cannot finalize after the lease. The HTTP client
            # has bounded component timeouts; the lease adds room for cleanup.
            job.lease_until = now + timedelta(seconds=max(60, route.timeout * 4 + 30))
            result = Claim(job.id, app.id, token, job.operation_id, snapshot, route)
            db.commit()
            return result
        return None


def _locked_claim(db, work):
    app = db.query(Application).filter_by(id=work.application_id).with_for_update().first()
    if app is None:
        return None, None
    job = db.query(ScoringJob).filter_by(id=work.job_id).populate_existing().with_for_update().first()
    if (job is None or job.application_id != app.id or job.state != "running"
            or job.lease_token != work.token or job.lease_until is None or job.lease_until <= _now()):
        return None, None
    return app, job


def complete(work: Claim, outcome: scoring_client.Outcome) -> bool:
    with dbm.session("immediate") as db:
        app, job = _locked_claim(db, work)
        if app is None:
            return False  # late response / lost lease: never write a result
        if app.status != "scoring" or not _matches(db, app, job):
            if app.status == "scoring":
                _fail(db, app, job, "stale_revision")
            else:
                job.state, job.failure_code = "cancelled", "stale_state"
                job.lease_token, job.lease_until = None, None
            db.commit()
            return False
        if not _valid_consents(db, app):
            _fail(db, app, job, "consent_expired")
            db.commit()
            return False
        route = scoring_client.transport()
        if (job.snapshot_sha256 != work.snapshot.sha256 or not _valid_route(route)
                or job.route_mac != _route_mac(route)):
            _fail(db, app, job, "route_changed")
            db.commit()
            return False
        res = outcome.result
        if res.get("evaluation_snapshot", {}).get("input_sha256") != job.snapshot_sha256:
            _fail(db, app, job, "invalid_result")
            db.commit()
            return False
        # Same persist path as synchronous scoring. No notification or decision.
        from .applications import persist_scoring
        revision = history.registered_revision(db, app)
        user = db.get(User, job.requested_by) if job.requested_by else None
        if outcome.event_code:
            audit.integration(db, outcome.event_code)
        sr = persist_scoring(db, app, revision, res, user)
        job.result_id = sr.id
        job.state, job.lease_token, job.lease_until = "done", None, None
        job.failure_code = None
        db.commit()
        return True


def reject(work: Claim, error: DomainError) -> None:
    with dbm.session("immediate") as db:
        app, job = _locked_claim(db, work)
        if app is None:
            return
        if app.status == "scoring":
            code = ({422: "input_rejected", 502: "response_invalid", 503: "configuration_invalid"}.get(
                error.status, "calculation_rejected") if _matches(db, app, job) else "stale_revision")
            _fail(db, app, job, code)
        else:
            job.state, job.failure_code = "cancelled", "stale_state"
            job.lease_token, job.lease_until = None, None
        db.commit()


def process_one() -> bool:
    work = claim()
    if work is None:
        return False
    # claim() has committed and closed its connection. No ORM object or
    # transaction survives this point, including timeout/network I/O.
    try:
        outcome = scoring_client.score_snapshot(work.snapshot, route=work.route, operation_id=work.operation_id)
    except DomainError as exc:
        reject(work, exc)
        return True
    except Exception as exc:
        # Worker failure leaves lease for bounded recovery, without raw details.
        emit("scoring.job_failed", error_type=type(exc).__name__)
        return True
    complete(work, outcome)
    return True


def process_bounded(limit=WORK_LIMIT) -> int:
    if type(limit) is not int or not 1 <= limit <= WORK_LIMIT:
        raise ValueError("invalid scoring job limit")
    # When opt-in is off and the queue has drained, avoid periodic SQLite
    # write locks (one cheap read query only). Existing queued work still drains.
    with dbm.session() as db:
        if not db.query(ScoringJob.id).filter(ScoringJob.state.in_(("queued", "running"))).first():
            return 0
    count = 0
    for _ in range(limit):
        if not process_one():
            break
        count += 1
    return count
