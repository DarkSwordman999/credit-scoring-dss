"""Research-only absolute evidence checklist, separate from the relative publication gate.

No transport or persistence path for bank attestations exists in this release.
The certificate-shaped input to evidence_checks() is a future internal contract,
not user-supplied model metrics. Even complete evidence permits review only,
never automatic pilot admission or decisions.
"""
from datetime import date
import math
import re

PILOT_MIN_EVENTS = 100
PILOT_MIN_REFERENCE = 200
PILOT_SLOPE = (0.8, 1.2)
PILOT_RATIO = (0.8, 1.25)
PILOT_PSI_MAX = 0.1


def _number(value):
    try:
        return value if type(value) in (float, int) and math.isfinite(value) else None
    except OverflowError:
        return None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _day(value):
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _hash(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def evidence_checks(evidence: dict | None) -> list[dict]:
    """Evaluate absolute criteria on *externally verified* pinned evidence.

    This helper does not verify signatures, data rights, or attestation truth.
    A future independent verifier must establish those facts before passing a
    record here; this release has no such integration and calls with None.
    """
    e = evidence or {}
    checks = []

    def add(key, requirement, ok, value=None):
        checks.append({"criterion": key, "requirement": requirement,
                       "status": "missing" if ok is None else "pass" if ok else "fail",
                       "observed": value})

    verified = (e.get("provenance") == "verified_bank_holdout"
                and e.get("source_authorized") is True
                and e.get("exact_target_90dpd_12m") is True
                and e.get("point_in_time_verified") is True
                and _hash(e.get("evidence_sha256")))
    add("provenance", "Проверенные разрешённые данные банка; цель 90+/12м; происхождение и признаки зафиксированы",
        verified if evidence is not None else None)

    names = ("reference_start", "reference_end", "holdout_start", "holdout_end",
             "model_frozen_at", "baseline_declared_at", "observed_through")
    days = [_day(e.get(name)) for name in names]
    independent = None
    if all(day is not None for day in days):
        r0, r1, h0, h1, frozen, declared, observed = days
        # The last loan's entire 12-month outcome window must be mature.
        try:
            last_maturity = h1.replace(year=h1.year + 1)
        except ValueError:
            last_maturity = h1.replace(year=h1.year + 1, day=28) if h1.year < 9999 else None
        independent = (r0 <= r1 < h0 <= h1 and frozen < h0 and declared < h0
                       and last_maturity is not None and last_maturity <= observed <= date.today()
                       and e.get("client_disjoint_verified") is True and e.get("holdout_unused_verified") is True)
    elif evidence is not None:
        independent = False
    add("independence", "Непересекающиеся периоды и клиенты; полный 12м исход; модель и план заморожены до holdout",
        independent)

    baseline = (isinstance(e.get("baseline_id"), str) and bool(e["baseline_id"].strip())
                and _hash(e.get("baseline_sha256")) and _hash(e.get("candidate_sha256"))
                and e.get("same_holdout_verified") is True
                and days[5] is not None and days[2] is not None and days[5] < days[2])
    add("baseline", "Baseline и параметры версии зафиксированы до holdout; сравнение на одной выборке",
        baseline if evidence is not None else None)
    n, bad, ref_n = [_count(e.get(name)) for name in ("n", "bad", "reference_n")]
    adequate = (n is not None and bad is not None and ref_n is not None
                and bad >= PILOT_MIN_EVENTS and n - bad >= PILOT_MIN_EVENTS and ref_n >= PILOT_MIN_REFERENCE)
    add("sample", f"≥{PILOT_MIN_EVENTS} дефолтов и недефолтов; ≥{PILOT_MIN_REFERENCE} в эталоне PSI",
        adequate if evidence is not None else None,
        {"n": n, "bad": bad, "reference_n": ref_n} if evidence is not None else None)

    def range_check(key, requirement, bounds):
        value = _number(e.get(key))
        add(key, requirement, None if value is None else bounds[0] <= value <= bounds[1], value)

    range_check("slope", "Наклон 0,80–1,20", PILOT_SLOPE)
    range_check("predicted_observed_ratio", "PD/факт 0,80–1,25", PILOT_RATIO)
    range_check("psi", "PSI ≤0,10 на независимом эталоне", (0.0, PILOT_PSI_MAX))
    cg, bg, cb, bb = [_number(e.get(name)) for name in (
        "candidate_gini", "baseline_gini", "candidate_brier", "baseline_brier")]
    comparison = None if any(v is None for v in (cg, bg, cb, bb)) else (
        -1 <= cg <= 1 and -1 <= bg <= 1 and 0 <= cb <= 1 and 0 <= bb <= 1
        and cg >= bg and cb <= bb)
    add("comparison", "На независимом holdout Gini ≥ baseline, Brier ≤ baseline", comparison)
    return checks


def research_pilot_status(report: dict | None) -> dict:
    """Fail closed: stored validation/monitoring metrics are not attestations."""
    report = report or {}
    calibration = report.get("calibration_fit")
    calibration = calibration if isinstance(calibration, dict) else {}
    provenance = report.get("provenance")
    diagnostics = {
        "provenance": provenance if provenance in ("demo_or_mixed", "unverified") else "unverified",
        "n": _count(report.get("n")),
        "bad": _count(report.get("bad")),
        "slope": _number(calibration.get("slope")),
        "predicted_observed_ratio": _number(report.get("predicted_observed_ratio")),
        "evidence": False,
    }
    return {
        "status": "blocked",
        "admitted": False,
        "eligible_for_review": False,
        "reason": "Нет независимо проверенных банковских данных и механизма допуска; реальное применение запрещено.",
        "checks": evidence_checks(None),
        "diagnostics": diagnostics,
    }
