"""Входящий обмен с АБС: сведения об обслуживании выданных кредитов — из них формируется целевая переменная
(просрочка 90+ дней за 12 месяцев) для проверки и мониторинга методики."""
from typing import Literal
from datetime import date

from fastapi import APIRouter, Depends
from ..request_limits import InputModel
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import audit
from ..db import get_db
from ..errors import Conflict, DomainError
from ..models import Loan
from ..security import abs_key

router = APIRouter(prefix="/api/integration", tags=["Интеграция с АБС"])


class LoanStateIn(InputModel):
    contract_number: str
    status: Literal["active", "closed", "default"]
    max_dpd_12m: int = Field(ge=0)
    outcome_observed_through: date | None = None  # до какой даты реально подтверждены исходы


class LoansIn(InputModel):
    loans: list[LoanStateIn]


@router.post("/abs/loans", summary="Сведения об обслуживании кредитов (АБС, заголовок X-API-Key)")
def loans_state(body: LoansIn, _: str = Depends(abs_key), db: Session = Depends(get_db)):
    if len({item.contract_number for item in body.loans}) != len(body.loans):
        raise DomainError("Повтор договора в одном пакете")
    found, missing = 0, []
    for item in sorted(body.loans, key=lambda x: x.contract_number):
        loan = (db.query(Loan).filter_by(contract_number=item.contract_number)
                .populate_existing().with_for_update().first())
        if loan is None:
            missing.append(item.contract_number)
            continue
        observed = item.outcome_observed_through
        if observed is not None:
            if observed < loan.issued_at or observed > date.today():
                raise DomainError("Дата наблюдения должна быть между выдачей и сегодняшним днём")
            if loan.outcome_observed_through is not None:
                if observed < loan.outcome_observed_through or item.max_dpd_12m < loan.max_dpd_12m:
                    raise Conflict("Устаревший или противоречивый накопительный исход; требуется сверка")
            # Первое подтверждение заменяет неподтверждённое значение старой записи.
            loan.outcome_observed_through = observed
            loan.max_dpd_12m = item.max_dpd_12m
        elif loan.outcome_observed_through is not None:
            raise Conflict("Для кредита с подтверждённым наблюдением требуется дата исхода")
        else:
            # Старый формат совместим с операционным учётом, но не подтверждает 12-месячный исход.
            loan.max_dpd_12m = max(loan.max_dpd_12m, item.max_dpd_12m)
        loan.status = item.status
        found += 1
    audit.integration(db, "abs", f"обслуживание кредитов: обновлено {found}, не найдено {len(missing)}",
                      direction="in", status="ok" if not missing else "warn")
    db.commit()
    return {"updated": found, "not_found": missing}
