"""Versioned PSI over unique applications; retrospective and actual PD never mixed."""
from datetime import datetime
import hashlib
import json
import math

from sqlalchemy.orm import Session

from ..models import ScoringResult
from ..scoring import metrics, scorecard

SCOPE = "first_complete_non_fallback_per_application"
REFERENCE_KEY = "psi_reference"
MODES = ("retrospective", "actual")


def model_fingerprint(m):
    return hashlib.sha256(json.dumps(m.params, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _valid_pd(p):
    return type(p) in (int, float) and math.isfinite(p) and 0 <= p <= 1


def cohort(db: Session, m, start: datetime | None, end: datetime):
    """Earliest complete score globally (not earliest *in window*).

    Stop-factor-only, missing features and fallback rows are not complete.
    Count repeat complete calls and all scoring calls separately in the window.
    Historical snapshots only; no mutable client or application features.
    """
    seen = set()
    retrospective, actual = [], []
    calls = complete_calls = repeats = unscorable = unique = 0
    q = (db.query(ScoringResult.application_id, ScoringResult.created_at, ScoringResult.model_id,
                  ScoringResult.pd, ScoringResult.score, ScoringResult.features, ScoringResult.fallback)
         .filter(ScoringResult.created_at < end)
         .order_by(ScoringResult.created_at, ScoringResult.id))
    for aid, when, model_id, pd, score, features, fallback in q.yield_per(1000):
        in_window = start is None or when >= start
        calls += int(in_window)
        if (fallback or not _valid_pd(pd) or type(score) not in (int, float) or not math.isfinite(score)
                or not isinstance(features, dict) or not features):
            continue
        if in_window:
            complete_calls += 1
        if aid in seen:
            repeats += int(in_window)
            continue
        seen.add(aid)
        if not in_window:
            continue
        unique += 1
        try:
            p = scorecard.pd_from_score(m.params, scorecard.score(m.params, features)[0])
            if not _valid_pd(p):
                raise ValueError("Invalid retrospective PD")
        except (ValueError, TypeError, KeyError, OverflowError, ZeroDivisionError):
            # Incompatible/missing snapshots cannot be silently removed from a
            # population. Report insufficient cohort rather than a biased PSI.
            unscorable += 1
        else:
            retrospective.append(p)
        if model_id == m.id:
            actual.append(pd)
    return {"retrospective": retrospective, "actual": actual, "calls": calls,
            "complete_calls": complete_calls, "repeat_calls": repeats,
            "unique": unique, "unscorable": unscorable}


def make_reference(db, m, start, end):
    rows = cohort(db, m, start, end)
    ref = {"version": metrics.PSI_VERSION, "scope": SCOPE,
           "model_id": m.id, "model_version": m.version, "params_sha256": model_fingerprint(m),
           "period": [start.isoformat() if start else None, end.isoformat()],
           **{k: rows[k] for k in ("calls", "complete_calls", "repeat_calls", "unique", "unscorable")}}
    for mode in MODES:
        ref[mode] = metrics.psi_reference(rows[mode])
    return ref


def comparison(db, m, start, end):
    rows = cohort(db, m, start, end)
    ref = (m.metrics or {}).get(REFERENCE_KEY)
    compatible = (isinstance(ref, dict) and ref.get("version") == metrics.PSI_VERSION
                  and ref.get("scope") == SCOPE and ref.get("model_id") == m.id
                  and ref.get("model_version") == m.version
                  and ref.get("params_sha256") == model_fingerprint(m))
    report = {"version": metrics.PSI_VERSION, "scope": SCOPE,
              **{k: rows[k] for k in ("calls", "complete_calls", "repeat_calls", "unique", "unscorable")},
              "n_scored": rows["unique"],
              "reference": ref if compatible else None}
    overlapping = False
    future_reference = False
    if compatible:
        try:
            ref_start, ref_end = ref["period"]
            ref_end = datetime.fromisoformat(ref_end)
            ref_start = datetime.fromisoformat(ref_start) if ref_start is not None else None
            if ref_start is not None and ref_start >= ref_end:
                raise ValueError("Invalid reference period")
            overlapping = (start is None or start < ref_end) and (ref_start is None or end > ref_start)
            future_reference = ref_start is not None and end <= ref_start
        except (KeyError, TypeError, ValueError):
            compatible = False
            report["reference"] = None
    for mode in MODES:
        baseline = ref.get(mode) if compatible else None
        report[mode] = {**metrics.psi_compare(baseline, rows[mode]), "n": len(rows[mode])}
    # Legacy numeric PD arrays cannot reconstruct application identity, exact
    # population or fixed binning. An explicit fresh validation is required.
    if not compatible:
        status = "legacy_reference" if (m.metrics or {}).get("reference_pd") is not None and ref is None else "incompatible_reference"
        for mode in MODES:
            report[mode]["status"] = status
    elif overlapping:
        for mode in MODES:
            report[mode].update(value=None, status="overlapping_reference")
    elif future_reference:
        for mode in MODES:
            report[mode].update(value=None, status="future_reference")
    elif rows["unscorable"] or ref.get("unscorable") != 0:
        report["retrospective"].update(value=None, status="incomplete_cohort")
    return report


def report_fields(report):
    """UI/API contract for persisted reports. Preserve legacy numbers as historical, not compatible."""
    details = report.details or {}
    stability = details.get("stability")
    if stability:
        return {"stability": stability, "psi_status": details.get("psi_status")}
    return {"stability": {"version": None, "status": "legacy_report", "historical_psi": report.psi},
            "psi_status": "legacy_report"}
