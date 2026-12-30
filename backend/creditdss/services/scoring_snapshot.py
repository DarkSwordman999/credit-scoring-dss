"""Versioned transaction snapshot. Contains derived, pseudonymous inputs, not raw PII.

The frozen object owns canonical JSON bytes. Each evaluation gets a fresh decoded
copy. The digest binds the response to the exact input; it is not authentication.
The private scoring API authenticates with the configured service key.
"""
import hashlib
import json
from dataclasses import dataclass

from sqlalchemy.orm import Session

from ..errors import DomainError
from ..scoring import engine, features, scorecard, stopfactors
from . import dossier

VERSION = 1
MAX_BYTES = 256 * 1024
BOOL_FEATURES = {"citizenship_rf", "bki_found", "bankruptcy", "abs_client", "salary_project",
                 "passport_valid", "in_stoplist", "in_rosfin"}
INT_FEATURES = {"age", "experience_months", "dependents", "term_months", "loans_count", "active_loans",
                "max_dpd", "current_dpd", "dpd30_12m", "inquiries_6m", "history_months",
                "client_since_months", "accounts_count", "bank_loans_count"}
BAD_INPUT = "Оценка недоступна: некорректные входные данные или методика"


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _exact(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("invalid fields")


def _positive_id(value):
    return type(value) is int and value > 0


def _minimal_params(params):
    # Do not transmit unrelated model metadata or unknown/free-form extras.
    if scorecard.validate(params):
        raise ValueError("invalid scorecard")
    result = {k: params[k] for k in ("base_points", "base_score", "base_odds", "pdo")}
    chars = []
    for ch in params["characteristics"]:
        projected = {k: ch[k] for k in ("feature", "label", "type")}
        if ch["type"] == "numeric":
            projected["bins"] = [{"min": b.get("min"), "max": b.get("max"),
                                  "points": b["points"], "text": b["text"]} for b in ch["bins"]]
        else:
            projected["bins"] = [{k: b[k] for k in ("values", "points", "text")} for b in ch["bins"]]
            projected["default_points"] = ch.get("default_points", 0)
            projected["default_text"] = ch.get("default_text", "прочее")
        chars.append(projected)
    result["characteristics"] = chars
    return result


def _validate(payload):
    _exact(payload, ("version", "application_id", "features", "product", "model", "policy"))
    if type(payload["version"]) is not int or payload["version"] != VERSION or not _positive_id(payload["application_id"]):
        raise ValueError("invalid version or ID")
    f = payload["features"]
    _exact(f, features.LABELS)
    for name, value in f.items():
        if name in BOOL_FEATURES:
            valid = type(value) is bool
        elif name in features.CHOICES:
            valid = type(value) is str and value in features.CHOICES[name]
        elif name in INT_FEATURES:
            valid = type(value) is int and scorecard._finite_number(value)
        else:
            valid = scorecard._finite_number(value)
        if not valid:
            raise ValueError("invalid feature")
    if f["term_months"] <= 0 or f["amount"] <= 0 or f["pdn"] < 0:
        raise ValueError("invalid feature range")
    product = payload["product"]
    _exact(product, ("base_rate", "min_amount", "max_amount", "min_term", "max_term"))
    if (not all(scorecard._finite_number(v) for v in product.values())
            or product["min_amount"] <= 0 or product["max_amount"] < product["min_amount"]
            or product["base_rate"] != f["rate"]
            or not _positive_id(product["min_term"]) or not _positive_id(product["max_term"])
            or product["min_term"] > product["max_term"]):
        raise ValueError("invalid product")
    model = payload["model"]
    _exact(model, ("id", "version", "params"))
    if not _positive_id(model["id"]) or not _positive_id(model["version"]) or canonical(_minimal_params(model["params"])) != canonical(model["params"]):
        raise ValueError("invalid model")
    pol = payload["policy"]
    _exact(pol, ("stop_factors", "classes", "matrix"))
    if not all(isinstance(pol[k], list) for k in pol):
        raise ValueError("invalid policy")
    classes = pol["classes"]
    if not classes or any(not isinstance(c, list) or len(c) != 2 or not isinstance(c[0], str) for c in classes):
        raise ValueError("invalid classes")
    bounds = [c[1] for c in classes[:-1]]
    if (classes[-1][1] is not None or not all(scorecard._finite_number(v) and 0 < v < 1 for v in bounds)
            or any(a >= b for a, b in zip(bounds, bounds[1:]))
            or len({c[0] for c in classes}) != len(classes)):
        raise ValueError("invalid class bounds")
    for sf in pol["stop_factors"]:
        _exact(sf, ("code", "description", "rule", "threshold", "active"))
        if (not isinstance(sf["code"], str) or not isinstance(sf["description"], str)
                or not isinstance(sf["rule"], str) or sf["rule"] not in stopfactors.RULES
                or type(sf["active"]) is not bool):
            raise ValueError("invalid stop factor")
        if (sf["threshold"] is not None and not scorecard._finite_number(sf["threshold"])) or (
                sf["active"] and stopfactors.RULES[sf["rule"]][1] and sf["threshold"] is None):
            raise ValueError("invalid threshold")
    for rule in pol["matrix"]:
        _exact(rule, ("risk_class", "pdn_from", "pdn_to", "decision", "amount_factor", "rate_add"))
        if (rule["risk_class"] not in [c[0] for c in classes]
                or rule["decision"] not in ("approve", "approve_changed", "reject")
                or not all(scorecard._finite_number(rule[k]) for k in ("pdn_from", "pdn_to", "amount_factor", "rate_add"))
                or rule["pdn_from"] >= rule["pdn_to"]):
            raise ValueError("invalid matrix rule")


@dataclass(frozen=True, slots=True)
class Snapshot:
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def payload(self) -> dict:
        return json.loads(self.data)

    @classmethod
    def from_payload(cls, payload: dict):
        try:
            data = canonical(payload)
            if len(data) > MAX_BYTES:
                raise ValueError("snapshot too large")
            decoded = json.loads(data)
            _validate(decoded)
            return cls(data)
        except (ValueError, KeyError, TypeError, OverflowError):
            raise DomainError(BAD_INPUT, 422) from None


def capture(db: Session, app_id: int) -> Snapshot:
    # SQLAlchemy session has autoflush=False; ensure our current transaction's
    # collected sources and application state are visible to our own queries.
    # No commit or independent session at this boundary.
    db.flush()
    d = dossier.build(db, app_id, require_complete=True)
    model = dossier.published_model(db)
    try:
        f = features.build(d)
        product = {k: d["product"][k] for k in ("base_rate", "min_amount", "max_amount", "min_term", "max_term")}
        return Snapshot.from_payload({"version": VERSION, "application_id": app_id, "features": f,
                                      "product": product, "model": {"id": model.id, "version": model.version,
                                                                     "params": _minimal_params(model.params)},
                                      "policy": dossier.policy(db)})
    except (ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError):
        raise DomainError(BAD_INPUT, 422) from None


def evaluate(snapshot: Snapshot, *, fallback: bool = False) -> dict:
    p = snapshot.payload()
    pol, model = p["policy"], p["model"]
    res = engine.evaluate_features(p["features"], p["product"],
                                   scorecard.default_params() if fallback else model["params"],
                                   pol["stop_factors"], pol["classes"], pol["matrix"])
    res.update({"model_id": None if fallback else model["id"],
                "model_version": None if fallback else model["version"], "fallback": fallback})
    return res


def response(snapshot: Snapshot) -> dict:
    result = evaluate(snapshot)
    # Legacy clients get the existing flat result; versioned callers also get
    # this correlation envelope. Never put the input snapshot into logs.
    result["snapshot"] = {"version": VERSION, "application_id": snapshot.payload()["application_id"],
                          "sha256": snapshot.sha256}
    return result
