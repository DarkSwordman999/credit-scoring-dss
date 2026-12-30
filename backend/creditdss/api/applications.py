"""Кредитные заявки: регистрация, досье, оценка, решения, документы (ПР 7-8, варианты использования
«Зарегистрировать заявку», «Просмотреть оценку и факторы», «Принять решение по заявке»,
«Утвердить решение кредитным комитетом»)."""
import hashlib
import json
import re
import uuid
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile
from fastapi.responses import FileResponse
from ..request_limits import InputModel
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, contains_eager, joinedload, load_only

from .. import appsettings, audit
from ..config import get_settings
from ..db import get_db
from ..errors import Conflict, DomainError, NotFound
from ..models import (FINAL_STATUSES, MODEL_STATUSES, RECOMMENDATIONS, ROLES, STATUSES, AbsData, Application,
                      ApplicationActiveClient, ApplicationRequest, AuditLog, BkiRequest, Client, Consent, CreditReport,
                      Decision, Document, Loan, Notification, PrivacyWithdrawalRequest, ScoringJob, ScoringResult, User,
                      Verification)
from ..scoring.features import CHOICES, LABELS, display
from ..security import require
from ..services import applications as svc, history as application_history, financial_terms
from ..services.privacy_events import notification_view

router = APIRouter(prefix="/api/applications", tags=["Заявки"])

STAFF = ("credit_officer", "underwriter", "head", "risk_analyst")
OFFICER = require("credit_officer")
VIEW = require(*STAFF)

ALLOWED_TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}
FILE_SIGNATURES = {".pdf": b"%PDF-", ".jpg": b"\xff\xd8\xff", ".png": b"\x89PNG\r\n\x1a\n"}


def _document_path(stored_name: str):
    root = get_settings().documents_dir.resolve()
    path = (root / stored_name).resolve()
    if path.parent != root or not re.fullmatch(r"[a-f0-9]{32}\.(?:pdf|jpg|png)", stored_name):
        raise NotFound("Файл документа не найден в хранилище")
    return path


def _safe_label(value: str, limit: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "", value).strip()[:limit]



class ClientIn(InputModel):
    last_name: str = Field(min_length=1, max_length=100)
    first_name: str = Field(min_length=1, max_length=100)
    middle_name: str = Field(default="", max_length=100)
    birth_date: date
    passport_series: str = Field(pattern=r"^[0-9]{4}$")
    passport_number: str = Field(pattern=r"^[0-9]{6}$")
    passport_issued: date | None = None
    citizenship: str = "РФ"
    reg_address: str = ""
    phone: str = ""
    email: str = ""


class EmploymentIn(InputModel):
    employment_type: Literal["employee", "self_employed", "pensioner", "unemployed"] = "employee"
    employer: str = ""
    position: str = ""
    experience_months: int = Field(default=0, ge=0, le=900)
    income_confirmed: float = Field(default=0, ge=0, allow_inf_nan=False)


class AppFieldsIn(InputModel):
    product_id: int
    amount: float = Field(gt=0, allow_inf_nan=False)
    term_months: int = Field(gt=0, le=600)
    purpose: str = ""
    channel: Literal["office", "online"] = "office"
    marital_status: Literal["single", "married", "divorced", "widowed"] = "single"
    dependents: int = Field(default=0, ge=0, le=20)
    education: Literal["higher", "secondary_special", "secondary"] = "secondary"
    housing: Literal["own", "mortgage", "rent", "parents"] = "own"


class ConsentIn(InputModel):
    kind: Literal["pd", "bki"]
    signed_at: date
    valid_until: date


class PrivacyWithdrawalIn(InputModel):
    kind: Literal["pd", "bki"]
    identity_verified: bool = False


class ApplicationIn(InputModel):
    client: ClientIn
    employment: EmploymentIn
    application: AppFieldsIn
    consents: list[ConsentIn] = Field(default_factory=list, max_length=2)
    expected_revision_id: int | None = Field(default=None, gt=0)


class DecisionIn(InputModel):
    reviewed_scoring_id: int | None = Field(default=None, gt=0)
    outcome: Literal["approve", "approve_changed", "reject", "docs"]
    refusal_reason_code: Literal["not_disclosed", "eligibility", "insufficient_verification", "affordability"] | None = None
    amount: float | None = None
    term_months: int | None = None
    rate: float | None = None
    comment: str = ""


class CommentIn(InputModel):
    comment: str = ""


def _get(db: Session, app_id: int, user: User) -> Application:
    app = db.get(Application, app_id)
    if app is None or (user.role == "credit_officer" and app.officer_id != user.id):
        raise NotFound("Заявка не найдена")
    return app


def _mask(user: User) -> bool:
    """Риск-аналитику персональные данные клиента не нужны — показываются обезличенными (Б-1)."""
    return user.role == "risk_analyst"


def _client_name(c: Client, masked: bool) -> str:
    if masked:
        return f"{c.last_name[:1]}*** {c.first_name[:1]}. {(c.middle_name or ' ')[:1]}."
    return c.full_name


def actions(user: User, app: Application, *, job_active: bool = False) -> list[str]:
    """Какие действия доступны пользователю по заявке — интерфейс показывает только их."""
    r, s = user.role, app.status
    out = []
    if r == "credit_officer":
        if s == "draft":
            out += ["edit", "register", "upload", "refuse"]
        if s in ("registered", "collecting"):
            out += ["collect", "refuse"]
        if s == "scoring" and job_active:
            out += ["refuse"]
        if s == "docs_required":
            out += ["upload", "return", "refuse"]
        if s in ("review", "committee"):
            out += ["upload", "refuse"]
        if s == "approved":
            out += ["issue", "refuse"]
    if r == "underwriter" and s == "review":
        out += ["decide", "rescore"]
    if r == "head" and s == "committee":
        out += ["committee"]
    return out


def _list_item(app: Application, sr: ScoringResult | None, masked: bool, decisions: list[Decision] | None = None,
               loan: Loan | None = None) -> dict:
    summary = svc.decision_summary(app, sr, decisions or [])
    if masked and summary["reason"]:
        summary["reason"] = "***"
    return {"id": app.id, "number": app.number, "created_at": app.created_at, "status": app.status,
            "status_name": STATUSES[app.status], "client_id": app.client_id, "client": _client_name(app.client, masked),
            "product": app.product.name, "amount": float(app.amount), "term_months": app.term_months,
            "channel": app.channel, "risk_class": sr.risk_class if sr else None,
            "pd": sr.pd if sr else None, "score": round(sr.score) if sr and sr.score is not None else None,
            "pdn": sr.pdn if sr else None, "recommendation": sr.recommendation if sr else None,
            "officer": app.officer.full_name if app.officer else "", "decided_at": app.decided_at,
            "loan_status": loan.status if loan else None,
            **summary}


def latest_by_app(db: Session, apps: list[Application]) -> tuple[dict, dict, dict]:
    """Последняя оценка, решения и кредит по каждой заявке — тремя запросами на страницу."""
    ids = [a.id for a in apps]
    scor, decs, loans = {}, {}, {}
    if ids:
        # Select the exact maximum score ID for each application on this page.
        # Do not deserialize older evaluations or large immutable snapshots:
        # the list/borrower summary needs only these projected fields.
        last_ids = (db.query(func.max(ScoringResult.id)).filter(ScoringResult.application_id.in_(ids))
                    .group_by(ScoringResult.application_id)).scalar_subquery()
        for sr in (db.query(ScoringResult).options(load_only(ScoringResult.id, ScoringResult.application_id,
                    ScoringResult.risk_class, ScoringResult.pd, ScoringResult.score, ScoringResult.pdn,
                    ScoringResult.recommendation, ScoringResult.stop_factors, ScoringResult.factors))
                   .filter(ScoringResult.id.in_(last_ids))):
            scor[sr.application_id] = sr
        for d in (db.query(Decision).options(joinedload(Decision.user))
                  .filter(Decision.application_id.in_(ids)).order_by(Decision.id)):
            decs.setdefault(d.application_id, []).append(d)
        for ln in db.query(Loan).filter(Loan.application_id.in_(ids)):
            loans[ln.application_id] = ln
    return scor, decs, loans


@router.get("", summary="Список заявок с отбором")
def list_applications(status: list[str] | None = Query(default=None), q: str = "", date_from: date | None = None,
                      date_to: date | None = None, mine: bool = False, page: int = Query(1, ge=1, le=1000), size: int = Query(50, ge=1, le=100),
                      product_id: int | None = None, risk_class: list[str] | None = Query(default=None),
                      user: User = Depends(VIEW), db: Session = Depends(get_db)):
    # The client FK is mandatory. Counting an unfiltered/number-only page
    # does not need the applicant table; a name/passport search still joins it.
    client_search = bool(q.strip() and not _mask(user))
    query = db.query(Application)
    if client_search:
        query = query.join(Client, Client.id == Application.client_id)
    if product_id:
        query = query.filter(Application.product_id == product_id)
    if risk_class:
        last = (db.query(func.max(ScoringResult.id)).group_by(ScoringResult.application_id)).scalar_subquery()
        query = query.filter(Application.id.in_(
            db.query(ScoringResult.application_id).filter(ScoringResult.id.in_(last),
                                                         ScoringResult.risk_class.in_(risk_class))))
    if status:
        query = query.filter(Application.status.in_(status))
    if q.strip():
        if _mask(user):
            query = query.filter(Application.number.icontains(q.strip(), autoescape=True))
        else:
            query = query.filter(or_(Application.number.icontains(q.strip(), autoescape=True), Client.last_name.icontains(q.strip(), autoescape=True),
                                     Client.passport_number == q.strip()))
    if date_from:
        query = query.filter(Application.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        query = query.filter(Application.created_at <= datetime.combine(date_to, datetime.max.time()))
    if user.role == "credit_officer":
        query = query.filter(Application.officer_id == user.id)
    total = query.count()
    if not client_search:
        query = query.join(Client, Client.id == Application.client_id)
    # Reuse the existing client join; product/officer are to-one relations.
    # This leaves filters, ownership, count and pagination unchanged and avoids
    # a separate lazy SELECT for each applicant in _list_item.
    apps = (query.options(contains_eager(Application.client), joinedload(Application.product),
                          joinedload(Application.officer))
            .order_by(Application.created_at.desc()).offset((max(page, 1) - 1) * size).limit(size).all())
    scor, decs, loans = latest_by_app(db, apps)
    return {"total": total, "items": [_list_item(a, scor.get(a.id), _mask(user), decs.get(a.id), loans.get(a.id))
                                      for a in apps]}


@router.get("/dictionaries", summary="Справочные значения анкеты, статусы, роли")
def dictionaries(user: User = Depends(require(*STAFF, "admin"))):
    return {"statuses": STATUSES, "recommendations": RECOMMENDATIONS, "choices": CHOICES, "labels": LABELS,
            "roles": ROLES, "model_statuses": MODEL_STATUSES}


@router.get("/clients/search", summary="Найти клиента по паспорту (для заполнения анкеты)")
def find_client(passport_series: str, passport_number: str, user: User = Depends(OFFICER),
                db: Session = Depends(get_db)):
    c = db.query(Client).filter_by(passport_series=passport_series.strip(),
                                   passport_number=passport_number.strip()).first()
    if c is None:
        return None
    apps = db.query(Application).filter_by(client_id=c.id, officer_id=user.id).order_by(Application.created_at.desc()).limit(10).all()
    if not apps:
        return None
    return {"client": _client_out(c, False),
            "applications": [{"id": a.id, "number": a.number, "created_at": a.created_at,
                              "status_name": STATUSES[a.status], "amount": float(a.amount)} for a in apps]}


def _client_out(c: Client, masked: bool) -> dict:
    d = {"id": c.id, "last_name": c.last_name, "first_name": c.first_name, "middle_name": c.middle_name,
         "full_name": _client_name(c, masked), "birth_date": c.birth_date, "passport_series": c.passport_series,
         "passport_number": c.passport_number, "passport_issued": c.passport_issued, "citizenship": c.citizenship,
         "reg_address": c.reg_address, "phone": c.phone, "email": c.email}
    if masked:
        d.update({"last_name": c.last_name[:1] + "***", "first_name": c.first_name[:1] + ".",
                  "middle_name": (c.middle_name or " ")[:1] + ".", "passport_number": "******",
                  "passport_series": "****", "passport_issued": None,
                  "reg_address": "***", "phone": "***", "email": "***",
                  "birth_date": date(c.birth_date.year, 1, 1)})
    return d


def card(db: Session, app: Application, user: User) -> dict:
    masked = _mask(user)
    emp = app.employment
    rev = application_history.current_revision(db, app.id)
    frozen = application_history.registered_revision(db, app) or (rev if app.status in FINAL_STATUSES else None)
    prod = dict(frozen.snapshot["product"]) if frozen else application_history.product_for(db, app)
    client_data = _client_out(app.client, masked)
    if frozen:
        client_data["birth_date"] = date.fromisoformat(frozen.snapshot["client"]["birth_date"])
        if masked:
            client_data["birth_date"] = date(client_data["birth_date"].year, 1, 1)
        client_data["citizenship"] = frozen.snapshot["client"]["citizenship"]
    employment_data = {"employment_type": emp.employment_type, "employer": "***" if masked else emp.employer,
                       "position": "***" if masked else emp.position, "experience_months": emp.experience_months,
                       "income_confirmed": float(emp.income_confirmed)}
    application_data = {"product_id": prod["id"], "product": prod["name"], "amount": float(app.amount),
                        "term_months": app.term_months, "purpose": "***" if masked else app.purpose,
                        "channel": app.channel, "marital_status": app.marital_status, "dependents": app.dependents,
                        "education": app.education, "housing": app.housing, "base_rate": prod["base_rate"]}
    if frozen:
        employment_data.update(frozen.snapshot["employment"])
        application_data.update({k: v for k, v in frozen.snapshot["application"].items()
                                 if k not in ("id", "number")})
    scorings = (db.query(ScoringResult).filter_by(application_id=app.id).order_by(ScoringResult.id.desc()).all())
    rep = db.query(CreditReport).filter_by(application_id=app.id).first()
    abs_ = db.query(AbsData).filter_by(application_id=app.id).first()
    req = db.query(BkiRequest).filter_by(application_id=app.id).first()
    loan = db.query(Loan).filter_by(application_id=app.id).first()
    intent = application_history.pending_issuance(db, app.id)
    sr = scorings[0] if scorings else None
    decisions = db.query(Decision).filter_by(application_id=app.id).order_by(Decision.id).all()
    final = next((d for d in reversed(decisions) if d.outcome in ("approve", "approve_changed", "reject")), None)
    reviewed = sr if final is None else next((sc for sc in scorings if sc.id == getattr(final, "scoring_result_id", None)), None)
    # A legacy final decision may have terms but no proof of which score was reviewed.
    draft_terms = (app.amount, app.term_months, app.product.base_rate) if app.status == "draft" else None
    terms_comparison = financial_terms.comparison(reviewed if reviewed is not None else sr, final,
                                                  comment_min=int(appsettings.get(db, "comment_min")),
                                                  legacy_unlinked=final is not None and reviewed is None,
                                                  draft_terms=draft_terms)
    # Only a boolean for an already accessible card; no extra application identifiers or PII.
    active = db.get(ApplicationActiveClient, app.client_id) if app.status not in FINAL_STATUSES else None
    job = (db.query(ScoringJob).filter_by(application_id=app.id)
           .order_by(ScoringJob.id.desc()).first())
    return {
        "legacy_active_conflict": bool(active and active.active_count > 1),
        "id": app.id, "number": app.number, "status": app.status, "status_name": STATUSES[app.status],
        "created_at": app.created_at, "registered_at": app.registered_at, "decided_at": app.decided_at,
        "officer": app.officer.full_name if app.officer else "",
        "revision_id": rev.id if rev else None, "revision_status": rev.stage if rev else "legacy_unknown",
        "identity_is_current": True,
        "product_snapshot": prod if frozen else None,
        "client": client_data, "employment": employment_data, "application": application_data,
        "privacy_requests_pending": [{"kind": r.kind, "status": r.status, "recorded_at": r.recorded_at}
                                     for r in db.query(PrivacyWithdrawalRequest).filter_by(application_id=app.id).all()],
        "consents": [{"kind": c.kind, "signed_at": c.signed_at, "valid_until": c.valid_until}
                     for c in db.query(Consent).filter_by(application_id=app.id).all()],
        "documents": [{"id": d.id, "kind": d.kind, "filename": "***" if masked else d.filename, "size": d.size, "uploaded_at": d.uploaded_at}
                      for d in db.query(Document).filter_by(application_id=app.id).order_by(Document.id).all()],
        "collection": None if req is None else {"status": req.status, "attempts": req.attempts,
                                                "next_attempt_at": req.next_attempt_at, "message": "***" if masked else req.message},
        "credit_report": None if rep is None else {
            "found": rep.found, "received_at": rep.received_at, "loans_count": rep.loans_count,
            "active_loans": rep.active_loans, "total_debt": float(rep.total_debt),
            "monthly_payments": float(rep.monthly_payments), "max_dpd": rep.max_dpd, "current_dpd": rep.current_dpd,
            "dpd30_12m": rep.dpd30_12m, "inquiries_6m": rep.inquiries_6m, "history_months": rep.history_months,
            "bankruptcy": rep.bankruptcy},
        "abs": None if abs_ is None else {
            "is_client": abs_.is_client, "client_since_months": abs_.client_since_months,
            "salary_project": abs_.salary_project, "salary_avg": float(abs_.salary_avg),
            "accounts_count": abs_.accounts_count, "deposits_balance": float(abs_.deposits_balance),
            "bank_loans_count": abs_.bank_loans_count, "bank_monthly_payments": float(abs_.bank_monthly_payments)},
        "verifications": [{"check": v.check, "passed": v.passed, "message": "***" if masked else v.message}
                          for v in db.query(Verification).filter_by(application_id=app.id).all()],
        "scoring": None if sr is None else _scoring_out(sr),
        "scoring_job": None if job is None else {"state": job.state, "attempts": job.attempts,
                                                  "failure_code": job.failure_code},
        "terms_comparison": terms_comparison,
        "scoring_history": [{"id": s.id, "created_at": s.created_at, "pd": s.pd, "risk_class": s.risk_class,
                             "recommendation": s.recommendation, "model_version": s.model.version if s.model else None,
                             "fallback": s.fallback, "policy_snapshot": s.policy_snapshot,
                             "application_revision_id": s.application_revision_id} for s in scorings],
        "decisions": [{"id": d.id, "scoring_result_id": d.scoring_result_id,
                       "application_revision_id": d.application_revision_id, "stage": d.stage, "outcome": d.outcome, "recommendation": d.recommendation,
                       "amount": float(d.amount) if d.amount is not None else None, "term_months": d.term_months,
                       "rate": d.rate, "comment": "***" if masked else d.comment, "refusal_reason_code": d.refusal_reason_code,
                       "created_at": d.created_at, "user": d.user.full_name}
                      for d in decisions],
        "issuance": None if intent is None else {"operation_id": intent.operation_id, "snapshot": intent.snapshot,
                                             "status": "confirmed" if loan and loan.issuance_intent_id == intent.id else "pending_reconciliation"},
        "loan": None if loan is None else {"contract_number": loan.contract_number, "issued_at": loan.issued_at,
                                           "amount": float(loan.amount), "term_months": loan.term_months,
                                           "rate": loan.rate, "status": loan.status, "issuance_intent_id": loan.issuance_intent_id, "max_dpd_12m": loan.max_dpd_12m, "outcome_observed_through": loan.outcome_observed_through},
        "notifications": [notification_view(n, masked)
                          for n in db.query(Notification).filter_by(application_id=app.id).all()],
        "refusal_reasons": svc.refusal_reasons(db, app.id) if app.status == "rejected" else [],
        "actions": [a for a in actions(user, app, job_active=bool(job and job.state in ("queued", "running"))) if not (intent and a == "refuse")],
        "user_limit": float(user.limit_amount) if user.limit_amount is not None else None,
    }


def _scoring_out(sr: ScoringResult) -> dict:
    feats = [{"name": k, "label": LABELS.get(k, k), "value": display(k, v)} for k, v in (sr.features or {}).items()]
    return {"id": sr.id, "application_revision_id": getattr(sr, "application_revision_id", None),
            "evaluation_snapshot_status": "captured" if getattr(sr, "evaluation_snapshot", None) else "legacy_unknown",
            "created_at": sr.created_at, "pd": sr.pd, "pd_status": "bank_calibration_unverified" if sr.pd is not None else "not_scored",
            "pd_interval": None, "score": sr.score, "risk_class": sr.risk_class,
            "pdn": sr.pdn, "stop_factors": sr.stop_factors, "factors": sr.factors, "features": feats,
            "policy_snapshot": getattr(sr, "policy_snapshot", None),
            "recommendation": sr.recommendation, "recommendation_name": RECOMMENDATIONS[sr.recommendation],
            "rec_amount": float(sr.rec_amount) if sr.rec_amount is not None else None, "rec_term": sr.rec_term,
            "rec_rate": sr.rec_rate, "fallback": sr.fallback, "duration_ms": sr.duration_ms,
            "model_version": sr.model.version if sr.model else None,
            "model_name": sr.model.name if sr.model else "Резервная методика (базовая скоринговая карта)"}


@router.post("", summary="Создать заявку (черновик)")
def create(body: ApplicationIn, user: User = Depends(OFFICER), db: Session = Depends(get_db),
           idempotency_key: str | None = Header(default=None, min_length=16, max_length=128,
                                                pattern=r"^[A-Za-z0-9._:-]+$")):
    if idempotency_key:
        # Same transaction and lock order as active-application admission.
        svc.lock_applications(db)
        key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest()
        payload_hash = hashlib.sha256(json.dumps(body.model_dump(mode="json"), sort_keys=True,
                                                separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        previous = db.get(ApplicationRequest, (user.id, key_hash))
        if previous:
            if previous.payload_hash != payload_hash:
                raise Conflict("Ключ операции уже использован для другой заявки")
            return card(db, _get(db, previous.application_id, user), user)
    svc.ensure_product(db, body.application.product_id)
    app = svc.create_draft(db, user, body.model_dump(exclude={"expected_revision_id"}))
    if idempotency_key:
        db.add(ApplicationRequest(officer_id=user.id, key_hash=key_hash,
                                  payload_hash=payload_hash, application_id=app.id))
    db.commit()
    return card(db, app, user)


@router.get("/{app_id}", summary="Карточка заявки: досье, оценка, факторы, решения")
def get_card(app_id: int, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return card(db, _get(db, app_id, user), user)


@router.post("/{app_id}/privacy-withdrawal-request", summary="Зарегистрировать запрос на отзыв согласия (ожидает рассмотрения)")
def privacy_withdrawal_request(app_id: int, body: PrivacyWithdrawalIn, user: User = Depends(require("head")),
                               db: Session = Depends(get_db)):
    """Не отзыв согласия и не удаление данных: только регистрация подтверждённого запроса."""
    if not body.identity_verified:
        raise DomainError("Сначала проверьте полномочия заявителя через доверенный канал")
    app = _get(db, app_id, user)
    db.refresh(app, with_for_update=True)
    request = db.query(PrivacyWithdrawalRequest).filter_by(application_id=app.id, kind=body.kind).one_or_none()
    if request is None:
        request = PrivacyWithdrawalRequest(application_id=app.id, recorded_by=user.id, kind=body.kind)
        db.add(request)
        db.flush()
        audit.log(db, user, "Зарегистрирован запрос на отзыв согласия", "privacy_request", request.id,
                  {"заявка": [None, app.id], "вид": [None, body.kind], "статус": [None, "pending_review"]})
        db.commit()
    return {"id": request.id, "kind": request.kind, "status": request.status, "recorded_at": request.recorded_at,
            "notice": "Ожидает рассмотрения ответственным. Согласие и данные не изменены; автоматического удаления нет."}


@router.put("/{app_id}", summary="Изменить черновик заявки")
def update(app_id: int, body: ApplicationIn, user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    svc.ensure_product(db, body.application.product_id)
    app = svc.update_draft(db, user, _get(db, app_id, user), body.model_dump(exclude={"expected_revision_id"}),
                           expected_revision_id=body.expected_revision_id)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/register", summary="Зарегистрировать заявку и собрать данные (С-1, С-2)")
def register(app_id: int, expected_revision_id: int | None = Query(default=None, gt=0),
             user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    app = svc.register(db, user, _get(db, app_id, user), expected_revision_id=expected_revision_id)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/collect", summary="Повторить запрос в БКИ и АБС")
def collect(app_id: int, user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    app = svc.collect(db, _get(db, app_id, user), user, manual=True)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/rescore", summary="Пересчитать оценку")
def rescore(app_id: int, user: User = Depends(require("underwriter")), db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    svc.rescore(db, user, app)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/decision", summary="Решение андеррайтера (С-11, С-12)")
def decision(app_id: int, body: DecisionIn, user: User = Depends(require("underwriter")),
             db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    svc.decide(db, user, app, body.outcome, body.amount, body.term_months, body.rate, body.comment, body.refusal_reason_code,
               reviewed_scoring_id=body.reviewed_scoring_id)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/committee", summary="Решение кредитного комитета")
def committee(app_id: int, body: DecisionIn, user: User = Depends(require("head")), db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    if body.outcome == "docs":
        raise DomainError("Кредитный комитет принимает решение: одобрить или отказать")
    svc.committee_decide(db, user, app, body.outcome, body.amount, body.term_months, body.rate, body.comment, body.refusal_reason_code,
                         reviewed_scoring_id=body.reviewed_scoring_id)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/return", summary="Документы получены — вернуть на рассмотрение")
def return_to_review(app_id: int, user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    app = svc.return_to_review(db, user, _get(db, app_id, user))
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/issue", summary="Кредит выдан (передача в АБС)")
def issue(app_id: int, user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    svc.issue(db, user, app)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/refuse", summary="Закрыть незавершённую заявку по отказу клиента")
def refuse(app_id: int, body: CommentIn, user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    app = svc.client_refused(db, user, _get(db, app_id, user), body.comment)
    db.commit()
    return card(db, app, user)


@router.post("/{app_id}/documents", summary="Прикрепить копию документа (PDF, JPG, PNG, до 20 МБ)")
async def upload(app_id: int, kind: str = Form(...), file: UploadFile = File(...), user: User = Depends(OFFICER),
                 db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    db.refresh(app, with_for_update=True)
    if "upload" not in actions(user, app):
        raise Conflict("В этом состоянии заявки документы не прикрепляются")
    ext = ALLOWED_TYPES.get(file.content_type or "")
    if ext is None:
        raise DomainError("Допустимые форматы: PDF, JPG, PNG")
    s = get_settings()
    limit = s.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise DomainError(f"Файл больше {s.max_upload_mb} МБ")
    if not data:
        raise DomainError("Пустой файл")
    if not data.startswith(FILE_SIGNATURES[ext]):
        raise DomainError("Содержимое файла не соответствует заявленному формату")
    s.ensure_dirs()
    stored = uuid.uuid4().hex + ext
    _document_path(stored).write_bytes(data)
    doc = Document(application_id=app.id, kind=_safe_label(kind, 50) or "документ",
                   filename=_safe_label((file.filename or stored).replace(chr(92), "/").rsplit("/", 1)[-1], 255) or stored,
                   content_type=file.content_type, size=len(data), stored_name=stored, uploaded_by=user.id)
    db.add(doc)
    audit.log(db, user, "Прикреплён документ", "application", app.number,
              {"документ": [None, f"{doc.kind}: {doc.filename}"]})
    try:
        db.commit()
    except Exception:
        _document_path(stored).unlink(missing_ok=True)
        raise
    return card(db, app, user)


@router.get("/{app_id}/documents/{doc_id}", summary="Скачать документ")
def download(app_id: int, doc_id: int, user: User = Depends(require("credit_officer", "underwriter", "head")),
             db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    doc = db.get(Document, doc_id)
    if doc is None or doc.application_id != app_id:
        raise NotFound("Документ не найден")
    path = _document_path(doc.stored_name)
    if not path.is_file():
        raise NotFound("Файл документа не найден в хранилище")
    audit.log(db, user, "Просмотр документа", "application", app.number,
              {"документ": [None, doc.filename]})
    db.commit()
    return FileResponse(path, media_type=doc.content_type, filename=doc.filename)


@router.delete("/{app_id}/documents/{doc_id}", summary="Удалить документ (черновик или запрос документов)")
def delete_document(app_id: int, doc_id: int, user: User = Depends(OFFICER), db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    db.refresh(app, with_for_update=True)
    if app.status not in ("draft", "docs_required"):
        raise Conflict("Удалять документы можно только в черновике или при запросе документов")
    doc = db.get(Document, doc_id)
    if doc is None or doc.application_id != app_id:
        raise NotFound("Документ не найден")
    path = _document_path(doc.stored_name)
    db.delete(doc)
    audit.log(db, user, "Удалён документ", "application", app.number, {"документ": [doc.filename, None]})
    db.commit()
    path.unlink(missing_ok=True)
    return card(db, app, user)


@router.get("/{app_id}/history", summary="Журнал действий по заявке")
def history(app_id: int, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    app = _get(db, app_id, user)
    rows = (db.query(AuditLog).filter(AuditLog.entity == "application", AuditLog.entity_id == app.number)
            .order_by(AuditLog.id).all())
    return [{"created_at": r.created_at, "user": r.user_login, "action": r.action, "changes": r.changes} for r in rows]
