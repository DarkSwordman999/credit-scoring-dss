"""Контракт созревшего банковского исхода; отсутствие наблюдения не означает нулевую просрочку."""
from datetime import date
from ..models import Loan


def anniversary(issued_at: date) -> date:
    try:
        return issued_at.replace(year=issued_at.year + 1)
    except ValueError:  # 29 февраля
        return issued_at.replace(year=issued_at.year + 1, day=28)


def known(loan: Loan, as_of: date | None = None) -> bool:
    limit = as_of or date.today()
    observed = loan.outcome_observed_through
    return observed is not None and anniversary(loan.issued_at) <= observed <= limit
