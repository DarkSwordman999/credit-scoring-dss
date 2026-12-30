"""Отчёты за произвольный период с выгрузкой в XLSX и PDF (С-16; ПР 7-8, вариант «Сформировать отчёт»)."""
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Response, Query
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


def _render(db, kind, date_from, date_to, format, full_data, detail_limit=None, detail_after=None):
    # All aggregate queries and the fully consumed workbook run in one read
    # snapshot. Export audit writes are deliberately outside this context.
    with reports.snapshot(db):
        rep = reports.build(db, kind, date_from, date_to, masked=not full_data,
                            detail_limit=pdf.MAX_ROWS if format == "pdf" else detail_limit,
                            detail_stream=format == "xlsx", detail_page=detail_limit is not None,
                            detail_after=detail_after)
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
           detail_limit: int | None = Query(None, ge=1, le=1000),
           detail_after_at: datetime | None = None,
           detail_after_id: int | None = Query(None, ge=1, le=2**63 - 1),
           user: User = Depends(require("head", "risk_analyst")), db: Session = Depends(get_db_long)):
    if kind not in reports.KINDS:
        raise DomainError("Неизвестный вид отчёта")
    if date_to < date_from or (date_to - date_from).days > 1096:
        raise DomainError("Период отчёта: не более трёх лет", status=422)
    if full_data and user.role != "head":
        raise DomainError("Полный отчёт доступен только руководителю", status=403)
    has_cursor = detail_after_at is not None or detail_after_id is not None
    if detail_limit is not None or has_cursor:
        if (kind != "applications" or format != "json" or detail_limit is None
                or (detail_after_at is None) != (detail_after_id is None)):
            raise DomainError("Пагинация детализации доступна только для JSON-отчёта по заявкам; нужен полный курсор", 422)
        if detail_after_at is not None and (detail_after_at.tzinfo is not None
                                            or not date_from <= detail_after_at.date() <= date_to):
            raise DomainError("Недопустимый курсор детализации", 422)
    cursor = (detail_after_at, detail_after_id) if has_cursor else None
    if format == "json" and not full_data:
        return _render(db, kind, date_from, date_to, format, full_data, detail_limit, cursor)
    with audit.export_operation(db, user, kind, format, full_data,
                                period=(date_from.isoformat(), date_to.isoformat())) as export_id:
        result = _render(db, kind, date_from, date_to, format, full_data, detail_limit, cursor)
    (response if format == "json" else result).headers["X-Export-ID"] = export_id
    return result
