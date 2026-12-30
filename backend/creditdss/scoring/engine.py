"""Расчёт оценки заявки (ПР 5-6, блок A3; ПР 7-8, диаграмма последовательности «Выполнить скоринг заявки»).

1. Проверить стоп-факторы; сработал хотя бы один — рекомендация «Отказ» с кодом (С-5).
2. Сформировать признаки (С-6), рассчитать PD и вклад факторов (С-9), ПДН (С-8).
3. Присвоить класс риска по порогам PD (С-7), сформировать рекомендацию и условия по матрице (С-10).
"""
import time

from ..errors import DomainError

from . import features as feat
from . import scorecard, stopfactors, terms

# С-7: пороги PD для классов риска (верхняя граница, не включительно)
DEFAULT_CLASSES = [["A", 0.02], ["B", 0.05], ["C", 0.10], ["D", 0.20], ["E", None]]

# С-10: матрица «класс риска × ПДН»: класс, ПДН от, ПДН до, рекомендация, множитель суммы, надбавка к ставке
DEFAULT_MATRIX = [
    ("A", 0.0, 0.5, "approve", 1.0, 0.0), ("A", 0.5, 0.8, "approve", 1.0, 1.0),
    ("A", 0.8, 99, "approve_changed", 0.7, 2.0),
    ("B", 0.0, 0.5, "approve", 1.0, 1.0), ("B", 0.5, 0.8, "approve_changed", 0.85, 2.0),
    ("B", 0.8, 99, "approve_changed", 0.6, 3.0),
    ("C", 0.0, 0.5, "approve_changed", 0.85, 3.0), ("C", 0.5, 0.8, "approve_changed", 0.7, 4.0),
    ("C", 0.8, 99, "reject", 0.0, 0.0),
    ("D", 0.0, 0.5, "approve_changed", 0.6, 6.0), ("D", 0.5, 99, "reject", 0.0, 0.0),
    ("E", 0.0, 99, "reject", 0.0, 0.0),
]


def _class_index(pd: float, classes: list) -> int:
    for i, (_, upper) in enumerate(classes):
        if upper is None or pd < upper:
            return i
    return len(classes) - 1


def risk_class(pd: float, classes: list) -> str:
    return classes[_class_index(pd, classes)][0]


def _select_rule(cls: str, pdn: float, matrix: list[dict]) -> dict | None:
    return next((r for r in matrix if r["risk_class"] == cls and r["pdn_from"] <= pdn < r["pdn_to"]), None)


def recommend(cls: str, pdn: float, amount: float, term: int, product: dict, matrix: list[dict]) -> dict:
    return _recommend_from_rule(_select_rule(cls, pdn, matrix), amount, term, product)


def _recommend_from_rule(rule: dict | None, amount: float, term: int, product: dict) -> dict:
    if rule is None or rule["decision"] == "reject":
        return {"recommendation": "reject", "rec_amount": None, "rec_term": None, "rec_rate": None}
    selected, reason = terms.choose_terms(product, amount, term, rule["amount_factor"], rule["rate_add"])
    if selected is None:
        return {"recommendation": "reject", "rec_amount": None, "rec_term": None, "rec_rate": None,
                "terms_rejection_reason": reason}
    decision = rule["decision"]
    if decision == "approve" and selected["rec_amount"] < amount:
        decision = "approve_changed"
    return {"recommendation": decision, **selected}


def evaluate(dossier: dict, params: dict, stop_factor_list: list[dict], classes: list, matrix: list[dict]) -> dict:
    """Результат оценки: PD, балл, класс, ПДН, стоп-факторы, факторы, признаки, рекомендация и условия."""
    t0 = time.perf_counter()
    try:
        f = feat.build(dossier)
    except (TypeError, ValueError, OverflowError, ZeroDivisionError, KeyError):
        raise DomainError("Оценка недоступна: некорректные входные данные или методика", 422) from None
    return evaluate_features(f, dossier["product"], params, stop_factor_list, classes, matrix, started=t0)


def evaluate_features(f: dict, product: dict, params: dict, stop_factor_list: list[dict],
                      classes: list, matrix: list[dict], *, started=None) -> dict:
    """Common calculation for both local scoring and the immutable transaction snapshot."""
    t0 = time.perf_counter() if started is None else started
    try:
        if any(isinstance(v, float) and not scorecard._finite_number(v) for v in f.values()):
            raise ValueError("nonfinite feature")
        if scorecard.validate(params):
            raise ValueError("invalid scorecard")
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        raise DomainError("Оценка недоступна: некорректные входные данные или методика", 422) from None
    hits = stopfactors.check(stop_factor_list, f)
    res = {"features": f, "pdn": f["pdn"], "stop_factors": hits, "pd": None, "score": None,
           "risk_class": None, "factors": []}
    if hits:
        # ПР 5-6, A3: при срабатывании стоп-фактора сразу формируется отказ, переход к сохранению результата
        res.update({"recommendation": "reject", "rec_amount": None, "rec_term": None, "rec_rate": None,
                    "policy_snapshot": {"schema": 1, "basis": "stop_factors",
                                        "stop_factor_codes": [hit["code"] for hit in hits]}})
    else:
        try:
            s, parts = scorecard.score(params, f)
            pd = scorecard.pd_from_score(params, s)
        except (TypeError, ValueError, OverflowError, ZeroDivisionError):
            raise DomainError("Оценка недоступна: некорректные входные данные или методика", 422) from None
        i = _class_index(pd, classes)
        cls = classes[i][0]
        res.update({"pd": round(pd, 5), "score": round(s, 1), "risk_class": cls,
                    "factors": scorecard.explain(parts)})
        # Select the rule once; record the exact same row and class threshold used by computation.
        rule = _select_rule(cls, f["pdn"], matrix)
        res.update(_recommend_from_rule(rule, float(f["amount"]), int(f["term_months"]), product))
        terms_rejection_reason = res.pop("terms_rejection_reason", None)
        res["policy_snapshot"] = {
            "schema": 1, "basis": "matrix" if rule is not None else "no_matching_rule",
            "risk_class": cls, "pd": pd, "pdn": f["pdn"],
            "pd_from": classes[i - 1][1] if i else 0.0, "pd_to": classes[i][1],
            "rule": {k: rule[k] for k in ("risk_class", "pdn_from", "pdn_to",
                                         "decision", "amount_factor", "rate_add")} if rule is not None else None,
            "recommendation": res["recommendation"],
        }
        if terms_rejection_reason:
            res["policy_snapshot"]["terms_rejection_reason"] = terms_rejection_reason
    res["duration_ms"] = int((time.perf_counter() - t0) * 1000)
    return res
