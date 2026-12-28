"""Exact decimal arithmetic for conditional, same-horizon expected loss."""
from __future__ import annotations

import multiprocessing
import re
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Sequence

DISCLAIMER = (
    "Исследовательский расчёт условных/агрегированных сценариев, не банковская IRB "
    "и не рекомендация на выдачу кредита. LGD/EAD не обучены без реальных данных. "
    "Не подключён к заявкам, скорингу и рабочей БД."
)
LIMITS = {"batch": 10_000, "grid": 1_000, "workers": 8, "amount": "1000000000000"}
_LABEL = re.compile(r"[A-Za-z0-9._-]{1,48}\Z")
Amount = Decimal | str | int


def _bounded_decimal(value: Amount, field: str, maximum: Decimal, scale: int) -> Decimal:
    # Explicit decimal input avoids binary float rounding and bool-as-int.
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise ValueError(f"{field}: укажите Decimal, целое или десятичную строку")
    if isinstance(value, str) and (len(value) > 64 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value)):
        raise ValueError(f"{field}: нужна обычная неотрицательная десятичная запись")
    if isinstance(value, int) and not 0 <= value <= maximum:
        raise ValueError(f"{field}: вне диапазона")
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field}: недопустимое число") from None
    if not number.is_finite() or not 0 <= number <= maximum:
        raise ValueError(f"{field}: допустимый диапазон 0..{maximum}")
    exponent = number.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -scale or exponent > 12:
        raise ValueError(f"{field}: максимум {scale} десятичных знаков")
    return number.copy_abs()


@dataclass(frozen=True, slots=True)
class Scenario:
    """Conditional/aggregated values. PD and LGD are fractions, EAD a money amount."""
    name: str
    pd: Amount
    lgd: Amount
    ead: Amount

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _LABEL.fullmatch(self.name):
            raise ValueError("name: 1..48 символов A-Z/a-z/0-9/._- (без персональных данных)")
        for field in ("pd", "lgd"):
            object.__setattr__(self, field, _bounded_decimal(getattr(self, field), field, Decimal(1), 8))
        object.__setattr__(self, "ead", _bounded_decimal(self.ead, "ead", Decimal(LIMITS["amount"]), 2))


@dataclass(frozen=True, slots=True)
class LossResult:
    scenario: Scenario
    expected_loss: Decimal
    loss_rate: Decimal | None


def calculate(scenario: Scenario) -> LossResult:
    if not isinstance(scenario, Scenario):
        raise ValueError("ожидается проверенный Scenario")
    with localcontext() as ctx:
        # Exact within stated bounds even if caller changes the Decimal context.
        ctx.prec = 40
        rate = scenario.pd * scenario.lgd
        return LossResult(scenario, rate * scenario.ead, rate if scenario.ead else None)


def _calculate_chunk(chunk: Sequence[Scenario]) -> list[LossResult]:
    return [calculate(scenario) for scenario in chunk]


def calculate_many(scenarios: Sequence[Scenario], workers: int = 1) -> list[LossResult]:
    """Bounded process pool; preserve input order, no hidden data or network access."""
    if type(workers) is not int or not 1 <= workers <= LIMITS["workers"]:
        raise ValueError("workers: целое число 1..8")
    if not isinstance(scenarios, Sequence) or not 1 <= len(scenarios) <= LIMITS["batch"]:
        raise ValueError("batch: 1..10000 сценариев")
    if any(not isinstance(item, Scenario) for item in scenarios):
        raise ValueError("batch: каждый сценарий должен быть Scenario")
    workers = min(workers, len(scenarios))
    if workers == 1:
        return _calculate_chunk(scenarios)
    # At most 'workers' tasks in flight, not one task per cheap multiplication.
    size = (len(scenarios) + workers - 1) // workers
    chunks = [scenarios[i:i + size] for i in range(0, len(scenarios), size)]
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        return [item for chunk in pool.map(_calculate_chunk, chunks) for item in chunk]


def compare(scenarios: Sequence[Scenario], workers: int = 1) -> list[tuple[LossResult, Decimal]]:
    """Compare only loss amounts in a common currency/horizon; no rankings/decisions."""
    if not isinstance(scenarios, Sequence) or not 2 <= len(scenarios) <= LIMITS["batch"]:
        raise ValueError("compare: 2..10000 сценариев")
    if any(not isinstance(item, Scenario) for item in scenarios):
        raise ValueError("compare: каждый сценарий должен быть Scenario")
    if len({item.name for item in scenarios}) != len(scenarios):
        raise ValueError("compare: имена сценариев должны различаться")
    results = calculate_many(scenarios, workers)
    with localcontext() as ctx:
        ctx.prec = 40
        return [(result, result.expected_loss - results[0].expected_loss) for result in results]


def sensitivity(
    base: Scenario,
    lgd_values: Sequence[Amount],
    ead_values: Sequence[Amount],
    workers: int = 1,
) -> list[tuple[LossResult, Decimal]]:
    """Cartesian grid of LGD/EAD assumption levels, PD held constant."""
    if not isinstance(base, Scenario):
        raise ValueError("base: ожидается Scenario")
    if (not isinstance(lgd_values, Sequence) or isinstance(lgd_values, (str, bytes))
            or not isinstance(ead_values, Sequence) or isinstance(ead_values, (str, bytes))
            or not 1 <= len(lgd_values) * len(ead_values) <= LIMITS["grid"]):
        raise ValueError("sensitivity: 1..1000 комбинаций LGD×EAD")
    grid = [
        Scenario(f"grid-{i}-{j}", base.pd, lgd, ead)
        for i, lgd in enumerate(lgd_values)
        for j, ead in enumerate(ead_values)
    ]
    baseline_el = calculate(base).expected_loss
    with localcontext() as ctx:
        ctx.prec = 40
        return [(result, result.expected_loss - baseline_el) for result in calculate_many(grid, workers)]
