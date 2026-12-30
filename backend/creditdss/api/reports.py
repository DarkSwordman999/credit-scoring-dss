"""Отчёты за произвольный период с выгрузкой в XLSX и PDF (С-16; ПР 7-8, вариант «Сформировать отчёт»)."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from .. import audit
from ..db import get_db_long
from ..models import User
from ..errors import DomainError
from ..security import require
from ..services import pdf, reports, xlsx

router = APIRouter(prefix="/api/reports", tags=["Отчёты"])


@router.get("", summary="Виды отчётов")
def kinds(user: User = Depends(require("head", "risk_analyst"))):
    return [{"kind": k, "title": v} for k, v in reports.KINDS.items()]


def _render(db, kind, date_from, date_to, format, full_data):
    rep = reports.build(db, kind, date_from, date_to, masked=not full_data)
    rep["meta"].append(("Режим данных", "полный" if full_data else "маскированный"))
    if format == "json":
        return rep
    name = f"{rep['title']} {date_from:%d.%m.%Y}-{date_to:%d.%m.%Y}"
    if format == "xlsx":
        return xlsx.response(xlsx.build_tables(rep["title"], rep["meta"], rep["summary"], rep["tables"]), name + ".xlsx")
    return pdf.response(pdf.build(rep["title"], rep["meta"] + [(k, str(v)) for k, v in rep["summary"]],
                                  rep["tables"]), name + ".pdf")


@router.get("/{kind}", summary="Сформировать отчёт; format=xlsx или pdf — выгрузка в файл")
def report(kind: str, date_from: date, date_to: date, response: Response,
           format: Literal["json", "xlsx", "pdf"] = "json", full_data: bool = False,
           user: User = Depends(require("head", "risk_analyst")), db: Session = Depends(get_db_long)):
    if kind not in reports.KINDS:
        raise DomainError("Неизвестный вид отчёта")
    if date_to < date_from or (date_to - date_from).days > 1096:
        raise DomainError("Период отчёта: не более трёх лет", status=422)
    if full_data and user.role != "head":
        raise DomainError("Полный отчёт доступен только руководителю", status=403)
    if format == "json" and not full_data:
        return _render(db, kind, date_from, date_to, format, full_data)
    with audit.export_operation(db, user, kind, format, full_data,
                                period=(date_from.isoformat(), date_to.isoformat())) as export_id:
        result = _render(db, kind, date_from, date_to, format, full_data)
    (response if format == "json" else result).headers["X-Export-ID"] = export_id
    return result
