"""Point-in-time aggregate monitoring; no changes to decision policy.

New breakdowns have fixed category vocabularies and complementary suppression.
They remain descriptive, neither lending eligibility nor fairness certification.
"""
from collections import defaultdict
import math

from sqlalchemy.orm import Session, load_only

from ..models import ScoringResult
from ..scoring import metrics

SEGMENT_MIN_N = 50
SEGMENT_MIN_OUTCOME = 10
OVERRIDE_MIN_N = 30
OVERRIDE_MIN_CATEGORY = 5
SEGMENT_GINI_FLOOR = 0.50  # Project AUC 0.75 educational reference, not a normative threshold.
CHANNELS = ("office", "online", "unknown")
RISK_CLASSES = ("A", "B", "C", "D", "E", "unknown")


def _valid_pd(pd):
    return type(pd) in (float, int) and math.isfinite(pd) and 0 <= pd <= 1


def _channel(sr):
    value = sr.features.get("channel") if isinstance(sr.features, dict) else None
    return value if value in ("office", "online") else "unknown"


def _suppressed_partition(groups, adequate):
    """If any nonempty group fails the threshold, hide all counts.

    The report also exposes global totals, so a single hidden bucket could be
    reconstructed by subtraction. Zero buckets are not presented as counts.
    """
    occupied = [items for items in groups.values() if items]
    return len(occupied) < 2 or any(not adequate(items) for items in occupied)


def channel_quality(records, model_id):
    """Stored PD from the evaluated version, known 90+/12m issued outcomes only."""
    groups = {key: [] for key in CHANNELS}
    for loan, sr in records:
        if sr.model_id != model_id or sr.fallback or not _valid_pd(sr.pd):
            continue
        groups[_channel(sr)].append((float(sr.pd), loan.max_dpd_12m >= 90))

    def adequate(items):
        bad = sum(y for _, y in items)
        return len(items) >= SEGMENT_MIN_N and min(bad, len(items)-bad) >= SEGMENT_MIN_OUTCOME

    report = {"dimension": "channel", "min_n": SEGMENT_MIN_N, "min_outcomes": SEGMENT_MIN_OUTCOME,
              "gini_floor": SEGMENT_GINI_FLOOR, "source": "archived_pd_matured_issued", "rows": []}
    if _suppressed_partition(groups, adequate):
        return {**report, "status": "suppressed"}
    for key, items in groups.items():
        if not items:
            continue
        pds, bad = map(list, zip(*items))
        n = len(items)
        actual = sum(bad) / n
        predicted = sum(pds) / n
        gini = metrics.gini(metrics.auc(pds, bad))
        report["rows"].append({"segment": key, "n": n, "bad": sum(bad),
                               "gini": gini, "ks": metrics.ks(pds, bad), "brier": metrics.brier(pds, bad),
                               "pd_mean": predicted, "default_rate": actual, "calibration_shift": predicted-actual,
                               "below_gini_floor": gini < SEGMENT_GINI_FLOOR})
    return {**report, "status": "evaluated"}


def matched_scores(db: Session, decisions):
    """Latest unambiguous score strictly before each decision.

    Prefer the exact linked score for new decisions; for legacy statistics only,
    the earlier conservative point-in-time inference is retained. It is not a
    persisted historical link. Never recover a broken explicit link by guessing.
    """
    decisions = list(decisions)
    if not decisions:
        return {}
    ids = list({d.application_id for d in decisions})
    latest = max(d.created_at for d in decisions)
    by_app = defaultdict(list)
    for offset in range(0, len(ids), 500):
        scores = (db.query(ScoringResult)
                  .options(load_only(ScoringResult.id, ScoringResult.application_id, ScoringResult.created_at,
                                     ScoringResult.recommendation, ScoringResult.risk_class,
                                     ScoringResult.rec_amount, ScoringResult.rec_rate, ScoringResult.application_revision_id))
                  .filter(ScoringResult.application_id.in_(ids[offset:offset+500]),
                          ScoringResult.created_at <= latest)
                  .order_by(ScoringResult.created_at.desc(), ScoringResult.id.desc()).all())
        for sr in scores:
            by_app[sr.application_id].append(sr)
    output = {}
    for d in decisions:
        candidates = [s for s in by_app[d.application_id] if s.created_at <= d.created_at]
        reviewed = getattr(d, "scoring_result_id", None)
        if reviewed is not None:
            exact = next((s for s in candidates if s.id == reviewed), None)
            if (exact is not None and exact.recommendation == d.recommendation
                    and exact.application_revision_id == d.application_revision_id):
                output[d.id] = exact
            continue
        if not candidates or candidates[0].created_at == d.created_at:
            continue
        if len(candidates) > 1 and candidates[1].created_at == candidates[0].created_at:
            continue
        score = candidates[0]
        # Live decision service selects max id. Imported records can disagree
        # with timestamp order; do not infer a match if these orderings differ.
        if score.id != max(s.id for s in candidates):
            continue
        if score.recommendation == d.recommendation:
            output[d.id] = score
    return output


def _risk(score):
    return score.risk_class if score is not None and score.risk_class in RISK_CLASSES[:-1] else "unknown"


def _disagreement(decision, score):
    """Stored categories/conditions, not presumed motivation or free comments."""
    if decision.recommendation not in ("approve", "approve_changed", "reject"):
        return "unmatched"
    if decision.recommendation != decision.outcome:
        return "category_changed"  # This is stored even without matching score.
    if decision.outcome == "reject":
        return "same_category"
    if score is None:
        return "unmatched"
    # Align with existing _differs: only less restrictive amount/rate are
    # recorded here. Term and stricter changes must not be inferred as reasons.
    if (decision.amount is None or decision.rate is None
            or score.rec_amount is None or score.rec_rate is None):
        return "unmatched"
    values = tuple(map(float, (decision.amount, decision.rate, score.rec_amount, score.rec_rate)))
    if not all(map(math.isfinite, values)):
        return "unmatched"
    amount = values[0] > values[2] + .005
    rate = values[1] < values[3] - .005
    if amount and rate:
        return "amount_and_rate"
    if amount:
        return "amount_above"
    if rate:
        return "rate_below"
    return "same_category_no_looser_terms"


def override_breakdown(db: Session, final, issued):
    """Independent monthly decisions and historical issued outcomes.

    Each partition is fixed; no identities, exact dates, comments or raw rows.
    """
    final = list(final)
    issued = list(issued)
    scores = matched_scores(db, [*final, *(d for _, d in issued)])
    by_class = {key: [] for key in RISK_CLASSES}
    # Categories indicate observable discrepancies, not human motives.
    category_keys = ("category_changed", "amount_above", "rate_below", "amount_and_rate",
                     "same_category", "same_category_no_looser_terms", "unmatched")
    by_category = {key: [] for key in category_keys}
    for d in final:
        score = scores.get(d.id)
        by_category[_disagreement(d, score)].append(d)
        if d.recommendation in ("approve", "approve_changed", "reject"):
            by_class[_risk(score)].append(d.recommendation != d.outcome)

    def adequate_overrides(items):
        # Require both directions of the binary rate.
        changed = sum(items)
        return len(items) >= OVERRIDE_MIN_N and min(changed, len(items)-changed) >= OVERRIDE_MIN_CATEGORY

    class_report = {"status": "suppressed", "rows": []}
    if not _suppressed_partition(by_class, adequate_overrides):
        class_report = {"status": "evaluated", "rows": [
            {"risk_class": k, "n": len(v), "n_override": sum(v), "rate": sum(v)/len(v)}
            for k, v in by_class.items() if v]}

    category_report = {"status": "suppressed", "rows": []}
    if not _suppressed_partition(by_category, lambda items: len(items) >= OVERRIDE_MIN_CATEGORY):
        category_report = {"status": "evaluated", "rows": [
            {"category": k, "n": len(v)} for k, v in by_category.items() if v]}

    # Restricted to issued + mature known labels and an unambiguous matched
    # pre-decision score; rejected applications have no inferred outcomes.
    outcome_groups = {key: [] for key in RISK_CLASSES[:-1]}
    for loan, d in issued:
        if d.created_at.date() >= loan.issued_at:  # no issuance timestamp; same day is ambiguous
            continue
        if d.outcome not in ("approve", "approve_changed") or d.recommendation not in (
                "approve", "approve_changed", "reject"):
            continue
        score = scores.get(d.id)
        if score is None or _risk(score) == "unknown":
            continue
        outcome_groups[_risk(score)].append((d.recommendation != d.outcome, loan.max_dpd_12m >= 90))

    def adequate_outcomes(items):
        for changed in (False, True):
            labels = [y for override, y in items if override == changed]
            if len(labels) < SEGMENT_MIN_N or min(sum(labels), len(labels)-sum(labels)) < SEGMENT_MIN_OUTCOME:
                return False
        return True

    outcomes_report = {"status": "suppressed", "rows": []}
    if not _suppressed_partition(outcome_groups, adequate_outcomes):
        rows = []
        for risk, items in outcome_groups.items():
            if not items:
                continue
            for changed in (False, True):
                labels = [y for override, y in items if override == changed]
                rows.append({"risk_class": risk, "category_changed": changed, "n": len(labels),
                             "bad": sum(labels), "default_rate": sum(labels)/len(labels)})
        outcomes_report = {"status": "evaluated", "rows": rows}

    return {"by_risk_class": class_report, "by_disagreement": category_report,
            "issued_by_risk_and_category": outcomes_report,
            "min_decisions": OVERRIDE_MIN_N, "min_category": OVERRIDE_MIN_CATEGORY,
            "min_issued": SEGMENT_MIN_N, "min_outcomes": SEGMENT_MIN_OUTCOME}
