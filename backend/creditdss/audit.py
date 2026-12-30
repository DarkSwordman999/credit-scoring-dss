"""Журнал аудита (С-18, П-13) и журнал обмена с внешними системами."""
from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace
from decimal import Decimal

from sqlalchemy.orm import Session

from .models import AuditLog, IntegrationLog, User
from .errors import DomainError
from . import audit_chain  # noqa: F401 — install ORM append hooks
from .operational_logging import correlation_id
from .services.privacy_events import EVENTS


def _plain(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def diff(obj, values: dict) -> dict:
    """Изменённые значения «было → стало» для записи в журнал; сами значения присваиваются объекту."""
    changes = {}
    for k, new in values.items():
        old = getattr(obj, k)
        if _plain(old) != _plain(new):
            changes[k] = [_plain(old), _plain(new)]
            setattr(obj, k, new)
    return changes


def log(db: Session, user: User | None, action: str, entity: str = "", entity_id: object = "",
        changes: dict | None = None) -> None:
    db.add(AuditLog(user_id=user.id if user else None, user_login=user.login if user else "система",
                    action=action[:200], entity=entity, entity_id=str(entity_id),
                    changes={k: [_plain(x) for x in v] if isinstance(v, (list, tuple)) else _plain(v)
                             for k, v in (changes or {}).items()}))


def integration(db: Session, event_code: str) -> None:
    """Only predefined event codes; no contact, raw exception, or free text."""
    system, status, direction, message = EVENTS[event_code]
    db.add(IntegrationLog(system=system, message=message, status=status, direction=direction,
                          event_code=event_code, correlation_id=correlation_id()))


def export_event(db: Session, user: User, correlation: str, kind: str, fmt: str,
                 full_data: bool, phase: str, *, period: tuple[str, str] | None = None) -> None:
    """A committed event describes processing, never client receipt/download."""
    actions = {
        "requested": "Запрошен полный просмотр" if fmt == "json" else "Запрошена выгрузка",
        "generated": "Сформирован полный просмотр" if fmt == "json" else "Сформирована выгрузка",
        "failed": "Ошибка формирования выгрузки" if fmt != "json" else "Ошибка формирования просмотра",
    }
    details = {"correlation_id": correlation, "phase": phase, "format": fmt, "full_data": full_data}
    if period:
        details["date_from"], details["date_to"] = period
    log(db, user, actions[phase], "report", kind, details)
    db.commit()


@contextmanager
def export_operation(db: Session, user: User, kind: str, fmt: str, full_data: bool,
                     *, period: tuple[str, str] | None = None):
    """Commit request first, then one terminal event after generation/failure.

    Any prior read transaction is discarded before writing the terminal event.
    The caller must materialize bytes/response data within this context.
    No successful response is released if the audit write itself fails.
    """
    actor = SimpleNamespace(id=user.id, login=user.login)
    correlation = correlation_id()
    try:
        export_event(db, actor, correlation, kind, fmt, full_data, "requested", period=period)
    except Exception:
        db.rollback()
        raise DomainError("Не удалось зарегистрировать запрос выгрузки", 503) from None
    try:
        yield correlation
        db.rollback()
        export_event(db, actor, correlation, kind, fmt, full_data, "generated", period=period)
    except Exception as exc:
        db.rollback()
        try:
            export_event(db, actor, correlation, kind, fmt, full_data, "failed", period=period)
        except Exception:
            db.rollback()
            raise DomainError("Не удалось зарегистрировать результат формирования", 503,
                              data={"export_id": correlation}) from None
        status = exc.status if isinstance(exc, DomainError) else 500
        raise DomainError("Не удалось сформировать запрошенные данные", status,
                          data={"export_id": correlation}) from None
