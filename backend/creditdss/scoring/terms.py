"""Common terms invariants (full and portable Basic editions, stdlib only).

Basic ships an exact local copy of this module; parity is checked by tests.
Money and rate limits are compared in decimal arithmetic, not binary floats.
"""
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN

AMOUNT_STEP = Decimal("1000")
CENT = Decimal("0.01")
MAX_MONEY = Decimal("999999999999.99")  # Full edition Numeric(14, 2)


def _decimal(value):
    if isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _money(value):
    d = _decimal(value)
    if d is None or not 0 < d <= MAX_MONEY:
        return None
    return d if d == d.quantize(CENT) else None


def _month(value):
    d = _decimal(value)
    return d if d is not None and 0 < d <= 2147483647 and d == d.to_integral_value() else None


def _rate(value):
    d = _decimal(value)
    if d is None or not 0 < d < 100:
        return None
    rounded = d.quantize(CENT, rounding=ROUND_HALF_EVEN)
    return rounded if 0 < rounded < 100 else None


def _ceil_step(amount):
    return (amount / AMOUNT_STEP).to_integral_value(rounding=ROUND_CEILING) * AMOUNT_STEP


def _floor_step(amount):
    return (amount / AMOUNT_STEP).to_integral_value(rounding=ROUND_FLOOR) * AMOUNT_STEP


def validate_product(product: dict, *, require_grid: bool = False) -> str | None:
    """Return a clear error for invalid product limits, without changing history."""
    low, high = _money(product.get("min_amount")), _money(product.get("max_amount"))
    lo_term, hi_term = _month(product.get("min_term")), _month(product.get("max_term"))
    if low is None or high is None or low > high:
        return "Неверные границы суммы продукта (положительные суммы в рублях и копейках, минимум не выше максимума)"
    if lo_term is None or hi_term is None or lo_term > hi_term:
        return "Неверные границы срока продукта (целые положительные месяцы, минимум не выше максимума)"
    if _rate(product.get("base_rate")) is None:
        return "Неверная базовая ставка: до и после округления до 0,01 п.п. требуется 0 < ставка < 100"
    if require_grid and _ceil_step(low) > _floor_step(high):
        return "Нет суммы, кратной 1 000 руб., в диапазоне продукта"
    return None


def validate_terms(product: dict, amount, term, rate, *, requested_amount=None,
                   require_grid: bool = False) -> str | None:
    """One common validator, preserving explicit manual overrides by default.

    Automatic recommendations additionally require a 1,000-ruble grid and a
    cap at the original request; an authorized manual decision can choose any
    valid amount in product bounds under the existing override rules.
    """
    error = validate_product(product)
    if error:
        return error
    a, t = _money(amount), _month(term)
    if a is None or not _money(product["min_amount"]) <= a <= _money(product["max_amount"]):
        return "Сумма вне диапазона продукта или недопустима точность суммы"
    if t is None or not _month(product["min_term"]) <= t <= _month(product["max_term"]):
        return "Срок вне диапазона продукта"
    if _rate(rate) is None:
        return "Неверная ставка: до и после округления до 0,01 п.п. требуется 0 < ставка < 100"
    if require_grid and a % AMOUNT_STEP != 0:
        return "Сумма рекомендации должна быть кратна 1 000 руб."
    if requested_amount is not None:
        cap = _money(requested_amount)
        if cap is None or a > cap:
            return "Сумма рекомендации не может превышать запрошенную сумму"
    return None


def choose_terms(product: dict, requested_amount, requested_term, amount_factor, rate_add) -> tuple[dict | None, str | None]:
    """Project the policy target onto feasible recommendation terms, or fail closed.

    Preserve the historic interpretation of the matrix multiplier as a target:
    it is clamped to product minimum/maximum, then projected onto the feasible
    grid. The product/request intersection is never widened. A rate is checked
    before AND after rounding; a term is not silently rewritten.
    """
    error = validate_product(product)
    if error:
        return None, error
    requested, term = _money(requested_amount), _month(requested_term)
    if requested is None:
        return None, "Неверная запрошенная сумма"
    if term is None or not _month(product["min_term"]) <= term <= _month(product["max_term"]):
        return None, "Запрошенный срок вне диапазона продукта"
    factor, add = _decimal(amount_factor), _decimal(rate_add)
    if factor is None or not 0 < factor <= 1:
        return None, "Недопустимый множитель суммы в одобряющем правиле"
    if add is None or not -50 <= add <= 50:
        return None, "Недопустимая надбавка к ставке в правиле"
    raw_rate = _decimal(product["base_rate"]) + add
    rate = _rate(raw_rate)
    if rate is None:
        return None, "Нет допустимой ставки после надбавки и округления"
    low, high = _money(product["min_amount"]), _money(product["max_amount"])
    first, last = _ceil_step(low), _floor_step(min(requested, high))
    if first > last:
        return None, "Нет суммы, кратной 1 000 руб., в пересечении лимитов продукта и запрошенной суммы"
    target = max(low, min(high, requested * factor))
    amount = max(first, min(last, _floor_step(target)))
    error = validate_terms(product, amount, term, rate, requested_amount=requested, require_grid=True)
    if error:  # defensive postcondition
        return None, error
    return {"rec_amount": float(amount), "rec_term": int(term), "rec_rate": float(rate)}, None
