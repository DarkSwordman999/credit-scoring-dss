"""Просмотр таблиц базы данных «как есть» — только чтение (для руководителя, риск-аналитика и администратора).

Персональные данные клиентов видит только руководитель кредитного отдела; администратору и риск-аналитику
они показываются скрытыми (Б-1). Хэши паролей не показываются никому.
"""
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
import re

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, Text, cast, func, select
from sqlalchemy.orm import Session

from .. import audit
from ..db import get_db
from ..errors import DomainError, NotFound
from ..models import Base, User
from ..security import require
from ..services.privacy_events import EVENTS, SYSTEMS, STATUSES, safe_integration

router = APIRouter(prefix="/api/data", tags=["Таблицы БД"])
VIEW = require("head", "risk_analyst", "admin")

HIDDEN = {("users", "password_hash")}
PII = {
    "clients": {"last_name", "first_name", "middle_name", "passport_number", "reg_address", "phone", "email",
                "birth_date", "passport_series", "passport_issued"},
    "notifications": {"recipient", "text"},
    "stoplist": {"full_name", "passport_number", "passport_series", "birth_date", "reason"},
    "credit_reports": {"raw"},
    "abs_data": {"raw"},
    "documents": {"filename", "stored_name", "kind"},
    "employments": {"employer", "position"},
    "integration_log": {"message"},
    "audit_log": {"changes"},
    "applications": {"purpose"},
    "decisions": {"comment"},
    "bki_requests": {"message"},
    "verifications": {"message"},

}


# Raw table view cannot bypass explicit audited head access to the full audit,
# or disclose old integration text/notification contact to ANY role.
ALWAYS_MASKED = {"integration_log": {"message"}, "audit_log": {"changes"},
                 "notifications": {"recipient", "text"}}


def _tables() -> dict:
    out = {}
    for mapper in Base.registry.mappers:
        t = mapper.local_table
        if t.name in {"application_requests", "audit_chain_state", "audit_chain_entries", "privacy_withdrawal_requests", "scoring_jobs"}:
            continue
        doc = (mapper.class_.__doc__ or "").strip().split("\n")[0]
        out[t.name] = {"table": t, "title": doc}
    return dict(sorted(out.items()))


def _masked(user: User) -> bool:
    return user.role != "head"


def _plain(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


@router.get("/tables", summary="Список таблиц с числом строк")
def tables(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    out = []
    for name, info in _tables().items():
        n = db.execute(select(func.count()).select_from(info["table"])).scalar()
        out.append({"name": name, "title": info["title"], "rows": n,
                    "columns": len([c for c in info["table"].columns if (name, c.name) not in HIDDEN])})
    return out


@router.get("/tables/{name}", summary="Строки таблицы (по 100), отбор по значению столбца")
def rows(name: str, page: int = Query(1, ge=1, le=1000), size: int = Query(100, ge=1, le=100), column: str = "", value: str = "",
         user: User = Depends(VIEW), db: Session = Depends(get_db)):
    info = _tables().get(name)
    if info is None:
        raise NotFound("Таблица не найдена")
    t = info["table"]
    masked = (PII.get(name, set()) if _masked(user) else set()) | ALWAYS_MASKED.get(name, set())
    cols = [c for c in t.columns if (name, c.name) not in HIDDEN]
    q = select(*cols)
    if column and value.strip():
        if column not in t.c or (name, column) in HIDDEN or column in masked:
            raise DomainError("Отбор по этому столбцу недоступен")
        col = t.c[column]
        if name == "integration_log":
            # Never offer substring searches over untrusted historical metadata.
            allowed = {"system": SYSTEMS, "direction": {"in", "out"}, "status": STATUSES,
                       "event_code": set(EVENTS)}
            if column in allowed:
                if value.strip() not in allowed[column]:
                    raise DomainError("Отбор по этому значению недоступен")
                q = q.where(col == value.strip())
            elif column == "correlation_id":
                if not re.fullmatch(r"[a-f0-9]{32}", value.strip()):
                    raise DomainError("Отбор по этому значению недоступен")
                q = q.where(col == value.strip())
            elif column in ("id", "created_at"):
                q = q.where(cast(col, String) == value.strip())
            else:
                raise DomainError("Отбор по этому столбцу недоступен")
        elif isinstance(col.type, (String, Text)):
            q = q.where(col.icontains(value.strip(), autoescape=True))
        else:
            q = q.where(cast(col, String) == value.strip())
    total = db.execute(select(func.count()).select_from(q.subquery())).scalar()
    pk = list(t.primary_key.columns)
    if pk:
        q = q.order_by(*[c.desc() for c in pk])
    data = db.execute(q.offset((max(page, 1) - 1) * size).limit(size)).mappings().all()
    items = [{k: ("***" if k in masked and r[k] not in (None, "") else _plain(r[k])) for k in r.keys()} for r in data]
    if name == "integration_log":
        for item in items:
            safe = safe_integration(SimpleNamespace(**item))
            item.update({k: safe[k] for k in ("system", "direction", "status", "event_code", "correlation_id")})
    if name == "notifications":
        for item in items:
            if item.get("status") not in ("simulated", "queued", "delivered"):
                item["status"] = "legacy_unknown"
    if page == 1:
        audit.log(db, user, "Просмотр таблицы БД", "table", name)
        db.commit()
    return {"name": name, "title": info["title"], "total": total,
            "columns": [{"name": c.name, "type": str(c.type), "pk": c.primary_key,
                         "fk": next((f.target_fullname for f in c.foreign_keys), None),
                         "masked": c.name in masked} for c in cols],
            "items": items}
