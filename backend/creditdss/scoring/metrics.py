"""Метрики качества и стабильности (С-13, С-15): ROC AUC, Gini, KS, PSI."""
import math


def auc(scores: list[float], bad: list[bool]) -> float | None:
    """ROC AUC для оценки риска: score — чем больше, тем выше риск (например, PD).
    Считается через ранги (статистика Манна — Уитни) с учётом равных значений."""
    n_bad = sum(1 for b in bad if b)
    n_good = len(bad) - n_bad
    if n_bad == 0 or n_good == 0:
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    rank_sum_bad = sum(r for r, b in zip(ranks, bad) if b)
    return (rank_sum_bad - n_bad * (n_bad + 1) / 2) / (n_bad * n_good)


def gini(a: float | None) -> float | None:
    return None if a is None else 2 * a - 1


def ks(scores: list[float], bad: list[bool]) -> float | None:
    """Статистика Колмогорова — Смирнова: максимальное расхождение распределений «плохих» и «хороших»."""
    n_bad = sum(1 for b in bad if b)
    n_good = len(bad) - n_bad
    if n_bad == 0 or n_good == 0:
        return None
    pairs = sorted(zip(scores, bad), key=lambda p: -p[0])
    cb = cg = 0
    best = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            if pairs[j][1]:
                cb += 1
            else:
                cg += 1
            j += 1
        best = max(best, abs(cb / n_bad - cg / n_good))
        i = j
    return best


def evaluate(pds: list[float], bad: list[bool]) -> dict:
    a = auc(pds, bad)
    return {"n": len(bad), "bad": sum(1 for b in bad if b),
            "default_rate": round(sum(1 for b in bad if b) / len(bad), 4) if bad else None,
            "auc": None if a is None else round(a, 4), "gini": None if a is None else round(gini(a), 4),
            "ks": None if (k := ks(pds, bad)) is None else round(k, 4)}


def psi(reference: list[float], current: list[float], bins: int = 10) -> float | None:
    """Индекс стабильности популяции по децилям эталонного распределения. PSI > 0,25 — существенный сдвиг."""
    if len(reference) < bins or not current:
        return None
    ref = sorted(reference)
    edges = [ref[int(len(ref) * k / bins)] for k in range(1, bins)]

    def shares(values):
        counts = [0] * bins
        for v in values:
            k = 0
            while k < len(edges) and v >= edges[k]:
                k += 1
            counts[k] += 1
        return [max(c / len(values), 1e-4) for c in counts]

    e, a = shares(reference), shares(current)
    return round(sum((ai - ei) * math.log(ai / ei) for ai, ei in zip(a, e)), 4)


def brier(pds: list[float], bad: list[bool]) -> float | None:
    """Показатель Брайера: средний квадрат разности прогнозной PD и факта дефолта (0 — идеально)."""
    if not pds:
        return None
    return sum((p - (1.0 if b else 0.0)) ** 2 for p, b in zip(pds, bad)) / len(pds)


def calibration(pds: list[float], bad: list[bool], classes: list) -> list[dict]:
    """Прогнозная PD против фактической доли дефолтов по классам риска. Расхождение отмечается, если факт
    отличается от прогноза больше чем на две стандартные ошибки доли (и в классе не меньше 30 кредитов)."""
    groups: dict[str, list] = {name: [0, 0.0, 0] for name, _ in classes}
    for p, b in zip(pds, bad):
        name = next((n for n, upper in classes if upper is None or p < upper), classes[-1][0])
        g = groups[name]
        g[0] += 1
        g[1] += p
        g[2] += 1 if b else 0
    out = []
    for name, (n, sum_pd, n_bad) in groups.items():
        if not n:
            out.append({"risk_class": name, "n": 0, "pd_mean": None, "default_rate": None, "deviates": False})
            continue
        pd_mean, rate = sum_pd / n, n_bad / n
        se = math.sqrt(max(pd_mean * (1 - pd_mean), 1e-12) / n)
        out.append({"risk_class": name, "n": n, "bad": n_bad, "pd_mean": round(pd_mean, 4),
                    "default_rate": round(rate, 4), "deviates": n >= 30 and abs(rate - pd_mean) > 2 * se})
    return out


def calibration_curve(pds: list[float], bad: list[bool], bins: int = 10) -> list[dict]:
    """Ordered approximately equal-count bins; never split identical forecasts."""
    if len(pds) != len(bad) or bins < 1:
        raise ValueError("Invalid calibration curve inputs")
    pairs = sorted(zip(pds, bad), key=lambda row: row[0])
    rows = []
    start = 0
    target = max(1, math.ceil(len(pairs) / bins))
    while start < len(pairs):
        end = min(start + target, len(pairs))
        while end < len(pairs) and pairs[end][0] == pairs[end - 1][0]:
            end += 1
        group = pairs[start:end]
        n = len(group)
        events = sum(int(y) for _, y in group)
        rows.append({"bin": len(rows) + 1, "n": n, "bad": events,
                     "pd_min": group[0][0], "pd_max": group[-1][0],
                     "pd_mean": sum(p for p, _ in group) / n,
                     "default_rate": events / n})
        start = end
    return rows


def calibration_slope(pds: list[float], bad: list[bool]) -> dict:
    """Diagnostic logistic regression y ~ intercept + slope*logit(PD).

    Not a fitted scoring policy or calibration deployment. Return unavailable
    for degenerate, separated or nonconvergent samples. No ML dependencies.
    """
    if len(pds) != len(bad):
        raise ValueError("Invalid calibration slope inputs")
    unavailable = {"intercept": None, "slope": None, "status": "insufficient_or_degenerate"}
    if not pds or not 0 < sum(bad) < len(bad) or any(not math.isfinite(p) or not 0 <= p <= 1 for p in pds):
        return unavailable
    x = [math.log(q / (1 - q)) for p in pds for q in [min(1-1e-12, max(1e-12, p))]]
    mean = sum(x)/len(x)
    centered = [v-mean for v in x]
    scale = math.sqrt(sum(v*v for v in centered)/len(x))
    if scale < 1e-10:
        return unavailable
    z = [v/scale for v in centered]
    a = math.log(sum(bad)/(len(bad)-sum(bad)))
    b = 0.0

    def loss(a, b):
        return sum(max(t, 0) + math.log1p(math.exp(-abs(t))) - int(y)*t
                   for v, y in zip(z, bad) for t in [a+b*v])

    for _ in range(60):
        predictions = [1/(1+math.exp(-max(-40, min(40, a+b*v)))) for v in z]
        w = [p*(1-p) for p in predictions]
        h00 = sum(w)
        h01 = sum(wi*v for wi, v in zip(w, z))
        h11 = sum(wi*v*v for wi, v in zip(w, z))
        g0 = sum(p-int(y) for p, y in zip(predictions, bad))
        g1 = sum((p-int(y))*v for p, y, v in zip(predictions, bad, z))
        det = h00*h11-h01*h01
        if det <= 1e-12 or min(h00, h11) < 1e-8:
            return unavailable
        da, db = (h11*g0-h01*g1)/det, (h00*g1-h01*g0)/det
        if max(abs(da), abs(db)) < 1e-7:
            if max(abs(a), abs(b)) > 40:
                return unavailable
            slope = b/scale
            return {"intercept": a-slope*mean, "slope": slope, "status": "evaluated"}
        before = loss(a, b)
        step = 1.0
        while step > 1e-8 and loss(a-step*da, b-step*db) > before + 1e-12:
            step /= 2
        if step <= 1e-8:
            return unavailable
        a, b = a-step*da, b-step*db
        if max(abs(a), abs(b)) > 60:
            return unavailable
    return unavailable


def threshold_metrics(pds: list[float], bad: list[bool], threshold: float) -> dict:
    """At a predefined PD cutoff, predicted high risk is PD >= cutoff."""
    if len(pds) != len(bad) or not 0 <= threshold <= 1:
        raise ValueError("Invalid threshold inputs")
    tp = sum(p >= threshold and y for p, y in zip(pds, bad))
    fp = sum(p >= threshold and not y for p, y in zip(pds, bad))
    fn = sum(p < threshold and y for p, y in zip(pds, bad))
    tn = sum(p < threshold and not y for p, y in zip(pds, bad))
    def ratio(a, b):
        return a/b if b else None
    return {"threshold": threshold, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": ratio(tp, tp+fp), "recall": ratio(tp, tp+fn),
            "false_positive_rate": ratio(fp, fp+tn), "false_negative_rate": ratio(fn, fn+tp),
            "default_rate_below_cutoff": ratio(fn, fn+tn)}


def psi_level(value: float | None) -> str:
    if value is None:
        return "insufficient_data"
    if value < .1:
        return "normal"
    if value <= .25:
        return "warning"
    return "action"
