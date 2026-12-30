"""Deterministic affordability comparison; not a new PD model or bank rule.

Every row uses one immutable scoring feature vector, never a current client
profile. Historic decisions without a verifiable scoring link expose values
but not a fabricated final PDN. The scoring engine's original PDN is unchanged.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext

APPROVALS = ("approve", "approve_changed")
POLICY = "demo_s11_v2"
PDN_THRESHOLDS = (Decimal("0.5"), Decimal("0.8"))
CENT = Decimal("0.01")
RATE_TOLERANCE = Decimal("0.005")


def _decimal(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _features(scoring):
    if scoring is None:
        return {}
    value = getattr(scoring, "features", None)
    return value if isinstance(value, dict) else {}


def basis(scoring, *, legacy_unlinked=False):
    f = _features(scoring)
    income = _decimal(f.get("income"))
    existing = _decimal(f.get("monthly_payments"))
    if income is not None and not CENT <= income <= Decimal("999999999999.99"):
        income = None
    if existing is not None and not 0 <= existing <= Decimal("999999999999.99"):
        existing = None
    source = "unavailable"
    if income is not None:
        salary = _decimal(f.get("salary_avg"))
        confirmed = _decimal(f.get("income_confirmed"))
        if f.get("salary_project") is True and income == salary:
            source = "abs_salary"
        elif income == confirmed:
            source = "confirmed_income"
        else:
            # Older feature rows can have income without its source. Use only
            # the saved amount; never claim it came from today's employment.
            source = "stored_scoring_income"
    if legacy_unlinked:
        status = "unlinked_legacy_decision"
        income = existing = None
        source = "unavailable"
    elif scoring is None:
        status = "no_scoring"
    elif income is None:
        status = "missing_income"
    elif existing is None:
        status = "missing_obligations"
    else:
        status = "available"
    return {"income": float(income) if income is not None else None,
            "income_source": source,
            "existing_monthly_payments": float(existing) if existing is not None else None,
            "basis_status": status}


def pdn_band(value: Decimal) -> str:
    if value < PDN_THRESHOLDS[0]:
        return "lt_50"
    if value < PDN_THRESHOLDS[1]:
        return "50_to_80"
    return "ge_80"


def row(amount, term, rate, financial_basis: dict):
    """Annuity and PDN with one saved income/debt base; no 9.99 sentinel.

    Return None instead of presenting impossible historical terms. Payment is
    rounded to cents for display; classify the unrounded PDN to avoid crossing
    a policy boundary only due to presentation rounding.
    """
    a, n, annual = map(_decimal, (amount, term, rate))
    if (a is None or n is None or annual is None or not CENT <= a <= Decimal("999999999999.99") or a != a.quantize(CENT)
            or not 0 < annual < 100 or not 0 < annual.quantize(CENT, rounding=ROUND_HALF_EVEN) < 100 or not 0 < n <= 2147483647 or n != n.to_integral_value()):
        return None
    with localcontext() as ctx:
        ctx.prec = 48
        r = annual / Decimal(1200)
        # Valid product rates are ~>=0.005 p.p. after validation. If a legacy
        # rate is too tiny to represent 1+r at this precision, use its zero-rate
        # limit instead of raising DivisionByZero or fabricating a large PDN.
        payment = a / n if 1 + r == 1 else a * r / (1 - (1 + r) ** (-int(n)))
        pdn = None
        if financial_basis["basis_status"] == "available":
            income = _decimal(financial_basis["income"])
            existing = _decimal(financial_basis["existing_monthly_payments"])
            if income and existing is not None:
                pdn = (existing + payment) / income
        return {"amount": float(a), "term_months": int(n), "rate": float(annual),
                "monthly_payment": float(payment.quantize(CENT, rounding=ROUND_HALF_EVEN)),
                "pdn": float(pdn) if pdn is not None else None,
                "pdn_band": pdn_band(pdn) if pdn is not None else None}


def comparison(scoring, final=None, *, comment_min: int = 20, legacy_unlinked=False, draft_terms=None):
    """`scoring` must be the actual reviewed score for a linked final decision.

    For a legacy unlinked final, only payment arithmetic on the saved monetary
    terms is allowed, and all PDN values are None. `final` is never a committee
    proposal or document request.
    """
    f = _features(scoring)
    b = basis(scoring, legacy_unlinked=legacy_unlinked)
    requested = row(f.get("amount"), f.get("term_months"), f.get("rate"), b)
    if scoring is None and final is None and draft_terms is not None:
        requested = row(*draft_terms, b)
    recommended = final_row = None
    if scoring is not None and scoring.recommendation in APPROVALS:
        recommended = row(scoring.rec_amount, scoring.rec_term, scoring.rec_rate, b)
    if final is not None and final.outcome in APPROVALS:
        final_row = row(final.amount, final.term_months, final.rate, b)
    return {"schema": 1, "policy": POLICY, "scoring_id": getattr(scoring, "id", None) if not legacy_unlinked else None,
            **b, "requested": requested, "recommended": recommended, "final": final_row,
            "pdn_thresholds": [float(t) for t in PDN_THRESHOLDS], "comment_min": comment_min}


def proposed_override(scoring, outcome, amount, term, rate):
    """Explain changes that require an explicit operator comment (demo С-11).

    Existing rules: changed outcome, higher amount, lower rate. Additional
    review triggers: any term change; any PDN band change relative to the
    recommended terms (requested terms if no recommendation exists); missing
    financial basis. A justified human decision stays possible within product
    bounds/authority; no automatic change to the scoring recommendation.
    """
    comp = comparison(scoring)
    reasons = []
    if scoring is None or outcome != scoring.recommendation:
        reasons.append("outcome_changed")
    proposed = None
    if outcome in APPROVALS:
        proposed = row(amount, term, rate, comp)
        rec = comp["recommended"]
        target = rec or comp["requested"]
        if rec is not None and proposed is not None:
            if _decimal(proposed["amount"]) > _decimal(rec["amount"]) + RATE_TOLERANCE:
                reasons.append("amount_increased")
            if _decimal(proposed["rate"]) < _decimal(rec["rate"]) - RATE_TOLERANCE:
                reasons.append("rate_decreased")
        if target is not None and proposed is not None:
            if proposed["term_months"] != target["term_months"]:
                reasons.append("term_changed")
            if target["pdn_band"] and proposed["pdn_band"] and proposed["pdn_band"] != target["pdn_band"]:
                reasons.append("pdn_band_changed")
        if comp["basis_status"] != "available" or proposed is None or proposed["pdn"] is None:
            reasons.append("financial_basis_missing")
    return reasons, proposed
