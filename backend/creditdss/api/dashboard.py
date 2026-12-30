"""Главная страница: очереди и показатели для роли пользователя."""
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import (STATUSES, Application, BkiRequest, IntegrationLog, MonitoringReport, ScoringModel, ScoringResult, User)
from ..security import current_user
from ..services import backup, stability

router = APIRouter(prefix="/api/dashboard", tags=["Главная"])


def _queue(db: Session, statuses: tuple, officer_id: int | None = None, limit: int = 8) -> list[dict]:
    q = db.query(Application).filter(Application.status.in_(statuses))
    if officer_id:
        q = q.filter(Application.officer_id == officer_id)
    return [{"id": a.id, "number": a.number, "client": a.client.full_name, "amount": float(a.amount),
             "status": a.status, "status_name": STATUSES[a.status], "created_at": a.created_at}
            for a in q.order_by(Application.created_at).limit(limit).all()]


def stop_factor_summary(db: Session, since: datetime) -> dict:
    """One latest scoring per application in period, not the number of rescoring attempts."""
    ranked = db.query(
        ScoringResult.id.label("id"),
        func.row_number().over(partition_by=ScoringResult.application_id,
                               order_by=(ScoringResult.created_at.desc(), ScoringResult.id.desc())).label("rank"),
    ).filter(ScoringResult.created_at >= since).subquery()
    rows = (db.query(ScoringResult.stop_factors)
            .join(ranked, ranked.c.id == ScoringResult.id).filter(ranked.c.rank == 1).yield_per(500))
    total = hit = 0
    by_code: dict[str, int] = {}
    for (factors,) in rows:
        total += 1
        if not factors:
            continue
        hit += 1
        for code in {f["code"] for f in factors if "code" in f}:
            by_code[code] = by_code.get(code, 0) + 1
    return {"n_scored": total, "n_stop_recommended": hit,
            "rate": round(hit / total * 100, 1) if total else None,
            "by_code": dict(sorted(by_code.items()))}


@router.get("")
def dashboard(user: User = Depends(current_user), db: Session = Depends(get_db)):
    scope = Application.officer_id == user.id if user.role == "credit_officer" else True
    counts = {s: n for s, n in db.query(Application.status, func.count()).filter(scope).group_by(Application.status).all()}
    since = datetime.now() - timedelta(days=30)
    decided = (db.query(Application.status, func.count()).filter(scope, Application.decided_at >= since)
               .group_by(Application.status).all())
    total = sum(n for _, n in decided)
    approved = sum(n for s, n in decided if s != "rejected")
    out = {"counts": counts, "statuses": STATUSES,
           "approval_rate_30d": round(approved / total * 100, 1) if total else None, "decided_30d": total,
           "today": db.query(Application).filter(scope, Application.created_at >= datetime.now().replace(
               hour=0, minute=0, second=0, microsecond=0)).count()}
    r = user.role
    if r in ("head", "risk_analyst"):
        out["stop_factor_summary_30d"] = stop_factor_summary(db, since)
    if r == "credit_officer":
        out["queues"] = [
            {"title": "Черновики", "items": _queue(db, ("draft",), user.id)},
            {"title": "Нужны документы", "items": _queue(db, ("docs_required",), user.id)},
            {"title": "Одобрены — ждут выдачи", "items": _queue(db, ("approved",), user.id)},
            {"title": "Сбор данных", "items": _queue(db, ("registered", "collecting"), user.id)},
        ]
        failed = (db.query(BkiRequest).join(Application, Application.id == BkiRequest.application_id)
                  .filter(scope, BkiRequest.status == "failed", Application.status == "collecting").count())
        out["alerts"] = [f"Не получены данные БКИ или АБС по заявкам: {failed} — повторите запрос"] if failed else []
    elif r == "underwriter":
        out["queues"] = [{"title": "На рассмотрении", "items": _queue(db, ("review",), limit=12)}]
        out["alerts"] = []
    elif r == "head":
        out["queues"] = [{"title": "Кредитный комитет", "items": _queue(db, ("committee",))}]
        waiting = db.query(ScoringModel).filter_by(status="approval").all()
        out["alerts"] = [f"Версия методики {m.version} ждёт утверждения" for m in waiting]
    elif r == "risk_analyst":
        last = db.query(MonitoringReport).order_by(MonitoringReport.period.desc(), MonitoringReport.id.desc()).first()
        out["queues"] = []
        out["monitoring"] = None if last is None else {"period": last.period, "psi": last.psi, "gini": last.gini,
                                                       "gini_ref": last.gini_ref, "alerts": last.alerts,
                                                       "psi_status": stability.report_fields(last)["psi_status"]}
        out["alerts"] = list(last.alerts) if last else []
        approved = db.query(ScoringModel).filter_by(status="approved").all()
        out["alerts"] += [f"Версия методики {m.version} утверждена — можно публиковать" for m in approved]
    else:
        errors = db.query(IntegrationLog).filter(IntegrationLog.status == "error",
                                                 IntegrationLog.created_at >= datetime.now() - timedelta(days=1)).count()
        backups = backup.listing()
        out["queues"] = []
        out["alerts"] = [f"Ошибок обмена за сутки: {errors}"] if errors else []
        out["admin"] = {"users": db.query(User).filter_by(active=True).count(),
                        "last_backup": backups[0] if backups else None}
    return out
