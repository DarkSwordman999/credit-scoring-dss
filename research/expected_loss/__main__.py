"""CLI: conditional expected loss, sensitivity and technical-only benchmark."""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
from decimal import Decimal
from statistics import median
from time import perf_counter

from .core import DISCLAIMER, LIMITS, LossResult, Scenario, calculate, calculate_many, compare, sensitivity


def _money_code(value: str) -> str:
    if not re.fullmatch(r"[A-Z]{3}", value):
        raise argparse.ArgumentTypeError("укажите общий трёхбуквенный код валюты (например RUB)")
    return value


def _int_in_range(minimum: int, maximum: int):
    def validate(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError("ожидается целое число") from None
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"допустимо {minimum}..{maximum}")
        return number
    return validate


def _common(parser, *, name=True):
    if name:
        parser.add_argument("--name", default="base", help="условное имя, не идентификатор клиента")
    parser.add_argument("--pd", required=True, help="вероятность дефолта, доля 0..1")
    parser.add_argument("--lgd", required=True, help="потери при дефолте, доля 0..1")
    parser.add_argument("--ead", required=True, help="экспозиция при дефолте, денежная сумма")


def _row(result: LossResult) -> dict:
    item = result.scenario
    return {
        "scenario": item.name, "pd": str(item.pd), "lgd": str(item.lgd), "ead": str(item.ead),
        "expected_loss": str(result.expected_loss),
        "loss_rate": str(result.loss_rate) if result.loss_rate is not None else None,
    }


def _amount_context(parser):
    parser.add_argument("--currency", required=True, type=_money_code,
                        help="единый код валюты для всех сценариев; конвертации нет")


def _workers(parser, default=1):
    parser.add_argument("--workers", type=_int_in_range(1, LIMITS["workers"]), default=default,
                        help="число процессов; по умолчанию последовательный расчёт")


def benchmark(size: int, workers: int, repeats: int) -> dict:
    """No training/quality/business claims: just repeatable arithmetic workload timing."""
    if not 2 <= size <= LIMITS["batch"] or not 2 <= workers <= LIMITS["workers"] or not 1 <= repeats <= 5:
        raise ValueError("benchmark: размер 2..10000, workers 2..8, repeats 1..5")
    cases = [
        Scenario(
            f"technical-{index}",
            Decimal(index % 100 + 1) / 1000,
            Decimal(index % 10 + 1) / 10,
            index % 20_000 + 1,
        )
        for index in range(size)
    ]
    baseline = calculate_many(cases)
    seq, parallel = [], []
    for _ in range(repeats):
        start = perf_counter()
        seq_result = calculate_many(cases)
        seq.append(perf_counter() - start)
        start = perf_counter()
        process_result = calculate_many(cases, workers)
        parallel.append(perf_counter() - start)
        if baseline != seq_result or baseline != process_result:
            raise RuntimeError("Нарушена детерминированность результата")
    seq_median, parallel_median = median(seq), median(parallel)
    return {
        "workload": "technical_test_only",
        "scenarios": size, "workers_requested": workers,
        "workers_effective": min(size, workers), "repeats": repeats,
        "python": platform.python_version(), "platform": platform.platform(),
        "logical_cpu_count": os.cpu_count(),
        "sequential_seconds": seq, "parallel_seconds": parallel,
        "sequential_median_seconds": seq_median, "parallel_median_seconds": parallel_median,
        "speedup": seq_median / parallel_median, "exact_equal": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=DISCLAIMER)
    commands = parser.add_subparsers(dest="command", required=True)
    single = commands.add_parser("calculate", help="один условный сценарий")
    _common(single)
    _amount_context(single)
    alternatives = commands.add_parser("compare", help="сравнение условных сценариев без ранжирования")
    alternatives.add_argument("--scenario", action="append", required=True, nargs=4,
                              metavar=("NAME", "PD", "LGD", "EAD"))
    _amount_context(alternatives)
    _workers(alternatives)
    stress = commands.add_parser("sensitivity", help="сетка предположений LGD и EAD")
    _common(stress)
    _amount_context(stress)
    _workers(stress)
    stress.add_argument("--lgd-values", nargs="+", required=True)
    stress.add_argument("--ead-values", nargs="+", required=True)
    perf = commands.add_parser("benchmark", help="технический seq/process benchmark, без данных клиентов")
    perf.add_argument("--size", type=_int_in_range(2, LIMITS["batch"]), default=10_000)
    perf.add_argument("--repeats", type=_int_in_range(1, 5), default=3)
    _workers(perf, default=2)
    args = parser.parse_args(argv)
    try:
        result = {"disclaimer": DISCLAIMER, "horizon_months": 12}
        if args.command == "benchmark":
            result.update(benchmark(args.size, args.workers, args.repeats))
        else:
            result["currency"] = args.currency
            if args.command == "compare":
                scenarios = [Scenario(*item) for item in args.scenario]
                result["baseline"] = scenarios[0].name
                result["scenarios"] = [
                    dict(_row(row), delta_expected_loss=str(delta))
                    for row, delta in compare(scenarios, args.workers)
                ]
            else:
                base = Scenario(args.name, args.pd, args.lgd, args.ead)
                result["baseline"] = _row(calculate(base))
                if args.command == "sensitivity":
                    result["scenarios"] = [
                        dict(_row(row), delta_expected_loss=str(delta))
                        for row, delta in sensitivity(base, args.lgd_values, args.ead_values, args.workers)
                    ]
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
