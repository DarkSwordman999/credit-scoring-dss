"""Data-free checks of the default expert policy; no applicant rows or fit."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import sys
from pathlib import Path

# Only the pure Python scoring modules are imported; no service/DB setup.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from creditdss.scoring import engine, scorecard, stopfactors

# Explicit prior hypotheses; age, history duration and number of active loans
# are deliberately not asserted globally monotone.
INTENDED = {
    "experience_months": 1, "income": 1, "pdn": -1,
    "max_dpd": -1, "dpd30_12m": -1, "inquiries_6m": -1,
    "amount_to_income": -1, "client_since_months": 1,
}
MATRIX_FIELDS = ("risk_class", "pdn_from", "pdn_to", "decision", "amount_factor", "rate_add")


def _close(x, y):
    return math.isclose(x, y, rel_tol=1e-11, abs_tol=1e-11)


def _probe_value(b):
    # A representative of a mathematical interval, never a person's record.
    if b["min"] is not None:
        return b["min"]
    if b["max"] is not None:
        return math.nextafter(float(b["max"]), -math.inf)
    return 0.0


def _fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _accepted_bad_params(p):
    """Probe the structural validator with invalid configurations, not borrowers."""
    def edit(key, mutate):
        q = copy.deepcopy(p)
        mutate(q)
        try:
            return key, not bool(scorecard.validate(q))
        except (ValueError, TypeError, OverflowError):
            return key, False

    pairs = [
        edit("nonfinite_base_odds", lambda q: q.update(base_odds=float("nan"))),
        edit("nonfinite_pdo", lambda q: q.update(pdo=float("inf"))),
        edit("boolean_base_points", lambda q: q.update(base_points=True)),
        edit("infinite_points", lambda q: q["characteristics"][0]["bins"][0].update(points=float("inf"))),
        edit("duplicate_characteristic", lambda q: q["characteristics"].append(q["characteristics"][0])),
        edit("empty_numeric_interval", lambda q: q["characteristics"][0]["bins"][1].update(
            max=q["characteristics"][0]["bins"][1]["min"])),
        edit("unknown_characteristic_type", lambda q: q["characteristics"][0].update(type="invalid")),
        edit("duplicate_category", lambda q: q["characteristics"][-3]["bins"].append(
            q["characteristics"][-3]["bins"][0])),
    ]
    # Empty interval needs both adjacent boundaries equal to preserve adjacency.
    def empty(q):
        bins = q["characteristics"][0]["bins"]
        bins[1]["max"] = bins[1]["min"]
        bins[2]["min"] = bins[1]["min"]
    pairs[5] = edit("empty_numeric_interval", empty)
    return [k for k, accepted in pairs if accepted]


def audit() -> dict:
    p = scorecard.default_params()
    chars = p["characteristics"]
    lo = float(p["base_points"])
    hi = lo
    neutral = lo
    monotone_pass, monotone_fail, unasserted = [], [], []
    bin_checks = boundary_checks = 0
    bin_failures = 0
    reference = {}
    alternatives = {}
    for c in chars:
        name = c["feature"]
        bins = c["bins"]
        points = [b["points"] for b in bins]
        values = []
        if c["type"] == "numeric":
            for b in bins:
                v = _probe_value(b)
                values.append(v)
                bin_checks += 1
                bin_failures += scorecard._match(c, v)[0] != b["points"]
            for left, right in zip(bins, bins[1:]):
                x = float(left["max"])
                assert x == right["min"]
                boundary_checks += 2
                bin_failures += scorecard._match(c, math.nextafter(x, -math.inf))[0] != left["points"]
                bin_failures += scorecard._match(c, x)[0] != right["points"]
            direction = INTENDED.get(name)
            if direction is not None:
                (monotone_pass if all(direction * (b-a) >= 0 for a,b in zip(points,points[1:]))
                 else monotone_fail).append(name)
            else:
                unasserted.append(name)
        else:
            for b in bins:
                for v in b["values"]:
                    values.append(v)
                    bin_checks += 1
                    bin_failures += scorecard._match(c, v)[0] != b["points"]
            # The abstract category default is part of the mathematical range.
            unknown = "__audit_unknown__"
            values.append(unknown)
            points.append(c.get("default_points", 0))
            bin_checks += 1
            bin_failures += scorecard._match(c, unknown)[0] != c.get("default_points", 0)
        lo += min(points)
        hi += max(points)
        neutral += (min(points) + max(points)) / 2
        reference[name] = values[0]
        alternatives[name] = values

    # Technical combinations, never stored or emitted. Not a sample of people.
    reconstruction_checks = reconstruction_failures = 0
    for name, values in alternatives.items():
        for v in values:
            f = {**reference, name: v}
            s, parts = scorecard.score(p, f)
            reconstruction_checks += 1
            if (not _close(s, p["base_points"] + sum(x["points"] for x in parts)) or
                not _close(s, neutral + sum(x["contribution"] for x in parts))):
                reconstruction_failures += 1

    # Score space, not records. Algebraic extrema disregard feature dependence.
    k = math.log(2) / p["pdo"]
    def analytic(s):
        return 1 / (1 + math.exp(math.log(p["base_odds"]) + k * (s-p["base_score"])))
    grid = sorted(set([lo, hi, p["base_score"]] + list(range(math.ceil(lo), math.floor(hi)+1))))
    pd = [scorecard.pd_from_score(p, s) for s in grid]
    pd_checks = {
        "finite_open_unit_interval": all(math.isfinite(x) and 0 < x < 1 for x in pd),
        "strictly_decreasing": all(a>b for a,b in zip(pd,pd[1:])),
        "reference_logistic_matches": all(_close(x, analytic(s)) for x,s in zip(pd,grid)),
        "pdo_doubles_good_bad_odds": all(
            _close((1-scorecard.pd_from_score(p,s+p["pdo"]))/scorecard.pd_from_score(p,s+p["pdo"]),
                   2*(1-x)/x) for s,x in zip(grid,pd)),
        "maximum_slope_bound": all(abs((b-a)/(t-s)) <= k/4+1e-12
                                   for a,b,s,t in zip(pd,pd[1:],grid,grid[1:])),
    }
    # Numeric bad data and unsupported score extremes should be rejected by
    # a boundary validator; audit reports existing behavior, makes no edits.
    def edge_call(fn):
        try:
            value = fn()
            if isinstance(value, float) and not math.isfinite(value):
                return "nonfinite"
            return "returned"
        except (ValueError, TypeError, OverflowError, ZeroDivisionError):
            return "exception"
    numeric = next(c for c in chars if c["type"] == "numeric")
    bad_edges = {
        "numeric_missing": edge_call(lambda: scorecard._match(numeric, None)),
        "numeric_nan": edge_call(lambda: scorecard._match(numeric, float("nan"))),
        "numeric_infinity": edge_call(lambda: scorecard._match(numeric, float("inf"))),
        "score_nan": edge_call(lambda: scorecard.pd_from_score(p, float("nan"))),
        "score_extreme": edge_call(lambda: scorecard.pd_from_score(p, 1e10)),
    }
    return {
        "kind": "mathematical_audit_not_empirical_validation",
        "source_sha256": _fingerprint([p, engine.DEFAULT_CLASSES, engine.DEFAULT_MATRIX, stopfactors.DEFAULTS]),
        "scorecard": {
            "characteristics": len(chars),
            "algebraic_score_bounds": [lo, hi],
            "calibration_base_score_inside_bounds": lo <= p["base_score"] <= hi,
            "pdo_log_odds_coefficient": k,
            "absolute_dpd_ds_upper_bound": k/4,
            "pd_at_base_score": scorecard.pd_from_score(p, p["base_score"]),
            "grid_points": len(grid),
            "pd_properties": pd_checks,
            "bin_checks": bin_checks,
            "boundary_checks": boundary_checks,
            "bin_failures": bin_failures,
            "intended_monotonic_pass": monotone_pass,
            "intended_monotonic_fail": monotone_fail,
            "numeric_not_assumed_monotonic": unasserted,
            "reconstruction_checks": reconstruction_checks,
            "reconstruction_failures": reconstruction_failures,
            "accepted_invalid_configurations": _accepted_bad_params(p),
            "direct_function_invalid_input_behavior": bad_edges,
        },
        "matrix": audit_matrix(),
        "empirical_metrics": None,
        "expected_loss": {"conditional_formula": "PD * LGD * EAD", "absolute_dEL_dS_bound_multiplier": k/4,
                          "same_horizon_required": True, "lgd_ead_empirical_validation": None},
    }


def audit_matrix():
    cls = engine.DEFAULT_CLASSES
    matrix = [dict(zip(MATRIX_FIELDS,row)) for row in engine.DEFAULT_MATRIX]
    endpoints = sorted({r[key] for r in matrix for key in ("pdn_from","pdn_to")})
    bands = list(zip(endpoints,endpoints[1:]))
    cells = []
    bad_cell = 0
    select_fail = 0
    for c,_ in cls:
        row = []
        for lo,hi in bands:
            rules = [r for r in matrix if r["risk_class"]==c and r["pdn_from"]<=lo and hi<=r["pdn_to"]]
            if len(rules) != 1:
                bad_cell += 1
                row.append(None)
                continue
            r = rules[0]
            row.append(r)
            for x in (lo,(lo+hi)/2,math.nextafter(hi,-math.inf)):
                select_fail += engine._select_rule(c,x,matrix) != r
        cells.append(row)
    class_checks = class_failures = 0
    for i,(_,upper) in enumerate(cls[:-1]):
        for value,expected in [(math.nextafter(upper,-math.inf),cls[i][0]),(upper,cls[i+1][0])]:
            class_checks+=1
            class_failures+=engine.risk_class(value,cls)!=expected
    severity = {"approve":0, "approve_changed":1, "reject":2}
    comparisons = []
    for i,row in enumerate(cells):
        for j,r in enumerate(row):
            if i+1<len(cells): comparisons.append((r,cells[i+1][j]))
            if j+1<len(row): comparisons.append((r,row[j+1]))
    decision_fail = amount_fail = rate_fail = rate_checked = 0
    for a,b in comparisons:
        if a is None or b is None:
            continue
        decision_fail += severity[a["decision"]] > severity[b["decision"]]
        amount_fail += a["amount_factor"] < b["amount_factor"]
        if a["decision"]!="reject" and b["decision"]!="reject":
            rate_checked+=1
            rate_fail += a["rate_add"] > b["rate_add"]
    return {
        "cells": len(cls)*len(bands), "coverage_or_overlap_failures": bad_cell,
        "selection_checks": (len(cls)*len(bands)-bad_cell)*3, "selection_failures": select_fail,
        "class_boundary_checks": class_checks, "class_boundary_failures": class_failures,
        "adjacent_comparisons": len(comparisons), "decision_monotonic_failures": decision_fail,
        "amount_factor_monotonic_failures": amount_fail, "nonreject_rate_comparisons": rate_checked,
        "rate_add_monotonic_failures": rate_fail,
        "outside_matrix_has_no_rule": all(engine._select_rule(c,-1,matrix) is None and
                                            engine._select_rule(c,endpoints[-1],matrix) is None for c,_ in cls),
        "scope": "raw matrix only; stop factors, product clamping and rounding are separate",
    }


def main():
    print(json.dumps(audit(), ensure_ascii=False, indent=2, allow_nan=False))
