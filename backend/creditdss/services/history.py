"""Historical decision evidence: exact score/revision and immutable ABS intent."""
import hashlib
import hmac
import json

from sqlalchemy.orm import Session

from ..config import get_settings
from ..errors import Conflict
from ..models import ApplicationRevision, Consent, IssuanceIntent, ScoringResult


def current_revision(db: Session, app_id: int):
    return (db.query(ApplicationRevision).filter_by(application_id=app_id)
            .order_by(ApplicationRevision.revision_no.desc()).first())


def assert_revision(db, app, expected_revision_id):
    rev = current_revision(db, app.id)
    if expected_revision_id != (rev.id if rev else None):
        raise Conflict("Анкета изменена в другой вкладке. Обновите карточку и проверьте данные повторно.")
    return rev


def live_product(app):
    p = app.product
    return {"id": p.id, "name": p.name, "active": p.active, "base_rate": p.base_rate,
            "min_amount": float(p.min_amount), "max_amount": float(p.max_amount),
            "min_term": p.min_term, "max_term": p.max_term}


def capture_revision(db, app, user, stage):
    """Requires application row lock (or own newly inserted draft)."""
    db.flush()
    prior = current_revision(db, app.id)
    # Expire foreign relations after edits; use the actual referenced rows,
    # including a newly selected client/product, not cached ORM relationships.
    db.expire(app, ["client", "employment", "product"])
    c, e = app.client, app.employment
    snapshot = {
        "schema": 1,
        "application": {"id": app.id, "number": app.number, "amount": float(app.amount),
                        "term_months": app.term_months, "channel": app.channel, "dependents": app.dependents,
                        "marital_status": app.marital_status, "education": app.education, "housing": app.housing},
        "client": {"birth_date": c.birth_date.isoformat(), "citizenship": c.citizenship},
        "employment": {"employment_type": e.employment_type, "experience_months": e.experience_months,
                       "income_confirmed": float(e.income_confirmed)},
        "product": live_product(app),
        "consents": [{"kind": c.kind, "signed_at": c.signed_at.isoformat(), "valid_until": c.valid_until.isoformat()}
                     for c in db.query(Consent).filter_by(application_id=app.id).order_by(Consent.kind).all()],
    }
    rev = ApplicationRevision(application_id=app.id, revision_no=1 if prior is None else prior.revision_no+1,
                              stage=stage, snapshot=snapshot, captured_by=user.id if user else None)
    db.add(rev)
    db.flush()
    return rev


def registered_revision(db, app):
    rev = current_revision(db, app.id)
    return rev if rev and rev.stage in ("registered", "review_refresh") else None


def product_for(db, app, *, revision_id=None):
    if revision_id is not None:
        rev = db.get(ApplicationRevision, revision_id)
        if rev is None or rev.application_id != app.id or rev.stage not in ("registered", "review_refresh"):
            raise Conflict("Исторический продукт не подтверждён")
    else:
        rev = registered_revision(db, app)
    return dict(rev.snapshot["product"]) if rev else live_product(app)


def reviewed_result(db, app, reviewed_scoring_id, *, require_revision=False):
    latest = (db.query(ScoringResult).filter_by(application_id=app.id)
              .order_by(ScoringResult.id.desc()).first())
    if latest is None or reviewed_scoring_id != latest.id:
        raise Conflict("Оценка изменилась или не указана. Обновите карточку и проверьте новую оценку.")
    rev = registered_revision(db, app)
    if rev is not None and latest.application_revision_id != rev.id:
        raise Conflict("Оценка относится к другой ревизии анкеты. Выполните новую оценку.")
    if require_revision and (rev is None or latest.application_revision_id != rev.id or not latest.evaluation_snapshot):
        raise Conflict("Историческая оценка не связана с подтверждённой ревизией. Нужна повторная оценка или ручная сверка.")
    return latest


def pending_issuance(db, app_id):
    return db.query(IssuanceIntent).filter_by(application_id=app_id).first()


def issuance_evidence(db, app, decision):
    """Do not reconstruct legacy links, even from timestamps."""
    rev = db.get(ApplicationRevision, decision.application_revision_id) if decision.application_revision_id else None
    sr = db.get(ScoringResult, decision.scoring_result_id) if decision.scoring_result_id else None
    if (rev is None or sr is None or rev.application_id != app.id or sr.application_id != app.id
            or sr.application_revision_id != rev.id or rev.stage not in ("registered", "review_refresh")
            or not sr.evaluation_snapshot or rev.captured_at > sr.created_at
            or sr.created_at > decision.created_at or sr.recommendation != decision.recommendation):
        raise Conflict("Нет подтверждённой связки решения, оценки и ревизии. Требуется ручная сверка; выдача запрещена.")
    frozen = rev.snapshot["product"]
    if sr.evaluation_snapshot.get("product") != {k: frozen[k] for k in ("base_rate", "min_amount", "max_amount", "min_term", "max_term")}:
        raise Conflict("Условия исторического продукта не подтверждены; требуется ручная сверка")
    return rev, sr


def payload_mac(payload):
    # No extra persisted name/passport/address. An HMAC (not public raw hash)
    # detects a changed ABS payload without duplicating identity in history.
    key = get_settings().token_secret.encode()
    return hmac.new(key, b"creditdss:abs-payload:v1:" +
                    json.dumps(payload, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"), allow_nan=False).encode(), hashlib.sha256).hexdigest()


def prepare_intent(db, app, decision, rev, sr, operation_id, payload, *, route):
    snapshot = {"schema": 1, "application_id": app.id, "decision_id": decision.id,
                "application_revision_id": rev.id, "scoring_result_id": sr.id,
                "amount": float(decision.amount), "term_months": decision.term_months, "rate": decision.rate,
                "product": dict(rev.snapshot["product"])}
    mac = payload_mac({"body": payload, "route": list(route)})
    intent = pending_issuance(db, app.id)
    if intent is not None:
        if (intent.decision_id != decision.id or intent.operation_id != operation_id
                or intent.snapshot != snapshot or not hmac.compare_digest(intent.payload_mac, mac)):
            raise Conflict("Параметры операции АБС изменились. Требуется ручная сверка; повтор запрещён.")
        return intent
    intent = IssuanceIntent(application_id=app.id, decision_id=decision.id, operation_id=operation_id,
                            snapshot=snapshot, payload_mac=mac)
    db.add(intent)
    db.flush()
    return intent
