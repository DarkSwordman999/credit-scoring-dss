"""Scoring uses one complete transaction snapshot for local and private service paths.

The ID-only endpoint is reserved for committed dossiers. Technical failures can
use the explicitly marked reserve methodology on the SAME captured features and
policy. Invalid input or an authentication/configuration rejection never scores
silently using another model.
"""
import httpx
from sqlalchemy.orm import Session

from .. import audit
from ..config import get_settings
from ..errors import DomainError
from . import scoring_snapshot as ss


def compute(db: Session, app_id: int) -> dict:
    """Legacy ID-only scoring; the service's own session sees committed data."""
    return ss.evaluate(ss.capture(db, app_id))


def fallback(db: Session, app_id: int, snapshot: ss.Snapshot | None = None) -> dict:
    return ss.evaluate(snapshot if snapshot is not None else ss.capture(db, app_id), fallback=True)


def _technical_failure(db, app_id, snapshot, error_type):
    audit.integration(db, "scoring", f"сервис скоринга недоступен ({error_type}); заявка {app_id} оценена "
                                     f"по резервной методике", status="error")
    return fallback(db, app_id, snapshot)


def score(db: Session, app_id: int) -> dict:
    snapshot = ss.capture(db, app_id)
    settings = get_settings()
    url = settings.scoring_url
    if not url:
        return ss.evaluate(snapshot)
    # No snapshot data leaves the API without the private service key.
    if not settings.scoring_key:
        return _technical_failure(db, app_id, snapshot, "MissingServiceKey")
    # Verify deterministic result, not only echoed IDs or a plausible PD.
    # This calculation is cheap; protects against stale/incorrect service code or
    # a misrouted response. Elapsed time is intentionally excluded.
    expected = ss.response(snapshot)
    try:
        r = httpx.post(url.rstrip("/") + "/score",
                       json={"application_id": app_id, "snapshot": snapshot.payload(),
                             "snapshot_sha256": snapshot.sha256},
                       headers={"X-Service-Key": settings.scoring_key},
                       timeout=settings.scoring_timeout, trust_env=False, follow_redirects=False)
        if r.status_code in (401, 403):
            raise DomainError("Оценка недоступна: ошибка доступа к сервису скоринга", 503)
        if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
            # In particular 422 is a rejected computation, not an outage.
            raise DomainError(ss.BAD_INPUT, 422)
        r.raise_for_status()
        result = r.json()
        if not isinstance(result, dict):
            raise ValueError("invalid scoring response")
        duration = result.get("duration_ms")
        if type(duration) is not int or duration < 0:
            raise ValueError("invalid duration")
        actual = {k: v for k, v in result.items() if k != "duration_ms"}
        reference = {k: v for k, v in expected.items() if k != "duration_ms"}
        if ss.canonical(actual) != ss.canonical(reference):
            raise ValueError("response does not match scoring snapshot")
        # No raw snapshot, attestation or financial payload goes to logging.
        result.pop("snapshot")
        return result
    except (httpx.HTTPError, ValueError, TypeError, OverflowError) as e:
        return _technical_failure(db, app_id, snapshot, type(e).__name__)
