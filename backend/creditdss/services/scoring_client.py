"""Scoring uses one complete transaction snapshot for local and private service paths.

The ID-only endpoint is reserved for committed dossiers. Technical failures can
use the explicitly marked reserve methodology on the SAME captured features and
policy. Invalid input, malformed response or authentication/configuration rejection never scores
silently using another model.
"""
import httpx
from sqlalchemy.orm import Session

from .. import audit
from ..config import get_settings
from ..errors import DomainError
from ..operational_logging import emit, correlation_id
from ..scoring import scorecard
from . import scoring_snapshot as ss


def compute(db: Session, app_id: int) -> dict:
    """Legacy ID-only scoring; the service's own session sees committed data."""
    return ss.evaluate(ss.capture(db, app_id))


def fallback(db: Session, app_id: int, snapshot: ss.Snapshot | None = None) -> dict:
    return ss.evaluate(snapshot if snapshot is not None else ss.capture(db, app_id), fallback=True)


def _technical_failure(db, app_id, snapshot, event_code):
    audit.integration(db, event_code)
    return fallback(db, app_id, snapshot)


def _rejected(message: str, status: int, code: str):
    # The registration transaction must roll back, so its DB event is not
    # committed. The correlated operational event records the rejection without
    # identifiers, exception text or snapshot/payload.
    emit("scoring.rejected", event_code=code, request_id=correlation_id(), status=status)
    return DomainError(message, status)


def _persistable_result(snapshot, result):
    p = snapshot.payload()
    result["evaluation_snapshot"] = {
        "schema": 1, "input_sha256": snapshot.sha256, "product": p["product"],
        "policy": p["policy"], "params": ss._minimal_params(scorecard.default_params()) if result.get("fallback") else p["model"]["params"],
        "fallback": bool(result.get("fallback")),
    }
    return result




def score(db: Session, app_id: int) -> dict:
    snapshot = ss.capture(db, app_id)
    return _persistable_result(snapshot, _score_captured(db, app_id, snapshot))


def _score_captured(db, app_id, snapshot):
    settings = get_settings()
    url = settings.scoring_url
    if not url:
        return ss.evaluate(snapshot)
    # A configured transport without credentials is a misconfiguration, not
    # a service outage. Never transmit or pick another methodology silently.
    if not settings.scoring_key:
        raise _rejected("Оценка недоступна: ошибка конфигурации сервиса скоринга", 503, "scoring.configuration_invalid")
    expected = ss.response(snapshot)
    try:
        r = httpx.post(url.rstrip("/") + "/score",
                       json={"application_id": app_id, "snapshot": snapshot.payload(),
                             "snapshot_sha256": snapshot.sha256},
                       headers={"X-Service-Key": settings.scoring_key},
                       timeout=settings.scoring_timeout, trust_env=False, follow_redirects=False)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
        return _technical_failure(db, app_id, snapshot, "scoring.reserve_network")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError):
        raise _rejected("Оценка недоступна: ошибка конфигурации сервиса скоринга", 503, "scoring.configuration_invalid") from None
    if 500 <= r.status_code < 600:
        return _technical_failure(db, app_id, snapshot, "scoring.reserve_5xx")
    if r.status_code in (401, 403):
        raise _rejected("Оценка недоступна: ошибка доступа к сервису скоринга", 503, "scoring.configuration_invalid")
    if 400 <= r.status_code < 500:
        raise _rejected(ss.BAD_INPUT, 422, "scoring.input_rejected")
    # Redirects, malformed successful payloads and mismatched attestations
    # indicate an untrusted protocol result. Fail closed, not reserve.
    if r.status_code != 200:
        raise _rejected("Оценка недоступна: некорректный ответ сервиса скоринга", 502, "scoring.response_invalid")
    try:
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
    except (ValueError, TypeError, OverflowError):
        raise _rejected("Оценка недоступна: некорректный ответ сервиса скоринга", 502, "scoring.response_invalid") from None
    result.pop("snapshot")
    return result
