"""Скоринговая карта: баллы по характеристикам заёмщика, перевод балла в вероятность дефолта (PD), вклад факторов.

Балл = базовые баллы + сумма баллов по характеристикам. Чем больше балл, тем ниже риск.
PD получается из балла по стандартной для скоринговых карт калибровке: каждые PDO баллов удваивают
отношение «хороших» заёмщиков к «плохим», а базовому баллу соответствует базовое отношение:
    шансы = base_odds · 2^((балл − base_score) / pdo),   PD = 1 / (1 + шансы).

Вклад характеристики (С-9) — отклонение её баллов от нейтрального значения (середины диапазона баллов
этой характеристики): положительный вклад снижает оценку риска, отрицательный — повышает.
"""
import copy
import math

from .features import LABELS, display

INF = None   # открытая граница интервала


def _num(feature, label, bins):
    return {"feature": feature, "label": label, "type": "numeric",
            "bins": [{"min": a, "max": b, "points": p, "text": t} for a, b, p, t in bins]}


def _cat(feature, label, bins, default_points=0, default_text="прочее"):
    return {"feature": feature, "label": label, "type": "category", "default_points": default_points,
            "default_text": default_text,
            "bins": [{"values": v, "points": p, "text": t} for v, p, t in bins]}


# Экспертная скоринговая карта — базовая (резервная) методика оценки. Её версия 1 публикуется при создании БД;
# риск-аналитик меняет баллы в новых версиях и проверяет их на истории выданных кредитов (С-13, С-14).
DEFAULT_SCORECARD: dict = {
    "base_points": 300,
    "base_score": 600,
    "base_odds": 50,
    "pdo": 20,
    "characteristics": [
        _num("age", "Возраст", [
            (INF, 23, 5, "моложе 23 лет"), (23, 30, 20, "23–29 лет"), (30, 45, 35, "30–44 года"),
            (45, 60, 40, "45–59 лет"), (60, INF, 25, "60 лет и старше")]),
        _num("experience_months", "Стаж на текущем месте", [
            (INF, 6, 0, "менее 6 месяцев"), (6, 12, 12, "от 6 до 12 месяцев"), (12, 36, 25, "от 1 до 3 лет"),
            (36, INF, 38, "более 3 лет")]),
        _num("income", "Доход", [
            (INF, 25000, 0, "менее 25 тыс. руб. в месяц"), (25000, 50000, 15, "25–50 тыс. руб. в месяц"),
            (50000, 100000, 28, "50–100 тыс. руб. в месяц"), (100000, INF, 38, "более 100 тыс. руб. в месяц")]),
        _num("pdn", "Долговая нагрузка (ПДН)", [
            (INF, 0.3, 45, "низкая: менее 30 % дохода"), (0.3, 0.5, 30, "умеренная: 30–50 % дохода"),
            (0.5, 0.7, 12, "высокая: 50–70 % дохода"), (0.7, INF, 0, "очень высокая: более 70 % дохода")]),
        _num("history_months", "Кредитная история", [
            (INF, 1, 10, "кредитной истории нет"), (1, 12, 5, "короткая: менее года"),
            (12, 36, 20, "от 1 до 3 лет"), (36, INF, 32, "длинная: более 3 лет")]),
        _num("max_dpd", "Просрочки в прошлом", [
            (INF, 1, 40, "просрочек не было"), (1, 30, 25, "были короткие просрочки до 30 дней"),
            (30, 90, 5, "была просрочка 30–89 дней"), (90, INF, -10, "была просрочка 90 дней и более")]),
        _num("dpd30_12m", "Просрочки 30+ дней за последний год", [
            (INF, 1, 30, "не было"), (1, 2, 10, "одна"), (2, INF, -5, "две и более")]),
        _num("inquiries_6m", "Запросы кредитной истории за 6 месяцев", [
            (INF, 3, 25, "мало: до 2"), (3, 6, 12, "3–5 запросов"), (6, INF, 0, "много: 6 и более")]),
        _num("active_loans", "Действующие кредиты", [
            (INF, 1, 18, "нет"), (1, 3, 25, "1–2 кредита"), (3, 5, 10, "3–4 кредита"), (5, INF, 0, "5 и более")]),
        _cat("salary_project", "Зарплатный проект Банка", [
            ([True], 25, "получает зарплату на карту Банка")], default_points=0, default_text="зарплата в другом банке"),
        _cat("housing", "Жильё", [
            (["own"], 20, "собственное жильё"), (["mortgage"], 15, "жильё в ипотеке"),
            (["parents"], 8, "живёт с родителями"), (["rent"], 0, "арендует жильё")]),
        _cat("education", "Образование", [
            (["higher"], 18, "высшее"), (["secondary_special"], 8, "среднее специальное"),
            (["secondary"], 0, "среднее")]),
        _num("amount_to_income", "Сумма кредита к годовому доходу", [
            (INF, 0.5, 25, "менее половины годового дохода"), (0.5, 1, 15, "от половины до годового дохода"),
            (1, 2, 5, "1–2 годовых дохода"), (2, INF, 0, "более двух годовых доходов")]),
        _num("client_since_months", "Отношения с Банком", [
            (INF, 1, 0, "новый клиент"), (1, 24, 8, "клиент менее 2 лет"), (24, INF, 18, "клиент 2 года и более")]),
    ],
}


def default_params() -> dict:
    return copy.deepcopy(DEFAULT_SCORECARD)


def _finite_number(value) -> bool:
    # bool is an int in Python, but not a numeric model parameter.
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _match(ch: dict, value) -> tuple[float, str]:
    if ch["type"] == "numeric":
        try:
            v = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Некорректный числовой признак скоринга") from None
        if isinstance(value, bool) or not math.isfinite(v):
            raise ValueError("Некорректный числовой признак скоринга")
        for b in ch["bins"]:
            lo, hi = b.get("min"), b.get("max")
            if (lo is None or v >= lo) and (hi is None or v < hi):
                return b["points"], b["text"]
        return 0, "вне диапазона"
    if type(value) in (float, int) and not _finite_number(value):
        raise ValueError("Некорректный категориальный признак скоринга")
    for b in ch["bins"]:
        if value in b["values"]:
            return b["points"], b["text"]
    return ch.get("default_points", 0), ch.get("default_text", "прочее")


def neutral(ch: dict) -> float:
    pts = [b["points"] for b in ch["bins"]]
    if ch["type"] == "category":
        pts.append(ch.get("default_points", 0))
    return (min(pts) + max(pts)) / 2


def score(params: dict, features: dict) -> tuple[float, list[dict]]:
    """Балл и разбивка по характеристикам."""
    if validate(params):
        raise ValueError("Некорректная конфигурация скоринга")
    total = float(params["base_points"])
    parts = []
    for ch in params["characteristics"]:
        name = ch["feature"]
        value = features.get(name)
        pts, text = _match(ch, value)
        total += pts
        parts.append({"feature": name, "label": ch["label"], "value": display(name, value), "bin": text,
                      "points": pts, "contribution": round(pts - neutral(ch), 2)})
    if not math.isfinite(total) or any(not math.isfinite(p["contribution"]) for p in parts):
        raise ValueError("Некорректный результат вычисления скоринга")
    return total, parts


def pd_from_score(params: dict, s: float) -> float:
    if (not _finite_number(s) or any(not _finite_number(params.get(k))
                                    for k in ("base_odds", "base_score", "pdo"))
            or params["pdo"] <= 0 or params["base_odds"] <= 0):
        raise ValueError("Некорректные параметры преобразования PD")
    try:
        # Keep identical floating-point calculation for valid historical settings.
        odds = params["base_odds"] * 2 ** ((s - params["base_score"]) / params["pdo"])
        pd = 1 / (1 + odds)
    except (OverflowError, ZeroDivisionError):
        raise ValueError("PD за числовым диапазоном") from None
    if not math.isfinite(pd) or not 0 < pd < 1:
        raise ValueError("PD за числовым диапазоном")
    return pd


def fit_base_odds(params: dict, scores: list[float], target_rate: float) -> float | None:
    """Базовые шансы, при которых средняя PD по выборке равна фактической доле дефолтов (перекалибровка:
    баллы и PDO не меняются, поэтому порядок заёмщиков и ROC AUC остаются прежними)."""
    if not scores or not 0 < target_rate < 1:
        return None

    def mean_pd(odds0: float) -> float:
        return sum(1 / (1 + odds0 * 2 ** ((s - params["base_score"]) / params["pdo"])) for s in scores) / len(scores)

    lo, hi = 1e-3, 1e6           # средняя PD убывает с ростом базовых шансов — делим отрезок пополам
    for _ in range(100):
        mid = math.sqrt(lo * hi)
        if mean_pd(mid) > target_rate:
            lo = mid
        else:
            hi = mid
    return round(math.sqrt(lo * hi), 2)


def explain(parts: list[dict], n: int = 5) -> list[dict]:
    """Пять факторов, сильнее всего повысивших оценку риска, и пять — сильнее всего понизивших (С-9)."""
    neg = sorted((p for p in parts if p["contribution"] < 0), key=lambda p: p["contribution"])[:n]
    pos = sorted((p for p in parts if p["contribution"] > 0), key=lambda p: -p["contribution"])[:n]
    out = []
    for p in neg:
        out.append({**p, "effect": "risk_up", "text": f"{p['label']}: {p['bin']} — повышает риск"})
    for p in pos:
        out.append({**p, "effect": "risk_down", "text": f"{p['label']}: {p['bin']} — снижает риск"})
    return out


def validate(params: dict) -> list[str]:
    """Проверка структуры и конечности параметров перед сохранением и расчётом."""
    if not isinstance(params, dict):
        return ["нет параметров"]
    errors = []
    for k in ("base_points", "base_score", "base_odds", "pdo"):
        if not _finite_number(params.get(k)):
            errors.append(f"не задан конечный числовой параметр {k}")
    if _finite_number(params.get("pdo")) and params["pdo"] <= 0:
        errors.append("PDO должен быть больше нуля")
    if _finite_number(params.get("base_odds")) and params["base_odds"] <= 0:
        errors.append("базовые шансы должны быть больше нуля")
    chars = params.get("characteristics")
    if not isinstance(chars, list) or not chars:
        return errors + ["нет характеристик"]
    seen = set()
    for ch in chars:
        if not isinstance(ch, dict):
            errors.append("неверная характеристика")
            continue
        name = ch.get("feature")
        if not isinstance(name, str) or name not in LABELS:
            errors.append("неизвестный признак")
            continue
        if name in seen:
            errors.append(f"{name}: повторный признак")
        seen.add(name)
        kind = ch.get("type")
        if kind not in ("numeric", "category"):
            errors.append(f"{name}: неизвестный тип")
            continue
        if not isinstance(ch.get("label"), str):
            errors.append(f"{name}: отсутствует подпись")
        bins = ch.get("bins")
        if not isinstance(bins, list) or not bins:
            errors.append(f"{name}: нет интервалов")
            continue
        if any(not isinstance(b, dict) for b in bins):
            errors.append(f"{name}: неверный интервал")
            continue
        categories = []
        for i, b in enumerate(bins):
            if not _finite_number(b.get("points")):
                errors.append(f"{name}: не заданы баллы")
            if not isinstance(b.get("text"), str):
                errors.append(f"{name}: отсутствует описание интервала")
            if kind == "numeric":
                lo, hi = b.get("min"), b.get("max")
                if ((lo is not None and not _finite_number(lo)) or
                    (hi is not None and not _finite_number(hi))):
                    errors.append(f"{name}: границы должны быть конечными числами")
                    continue
                if lo is None and i != 0 or hi is None and i != len(bins) - 1:
                    errors.append(f"{name}: открытая внутренняя граница")
                if lo is not None and hi is not None and lo >= hi:
                    errors.append(f"{name}: пустой/обратный интервал")
            else:
                vals = b.get("values")
                if not isinstance(vals, list) or not vals:
                    errors.append(f"{name}: нет значений категории")
                    continue
                for v in vals:
                    if not (isinstance(v, (str, bool)) or _finite_number(v) or v is None):
                        errors.append(f"{name}: недопустимое значение категории")
                        continue
                    if v in categories:
                        errors.append(f"{name}: повторное значение категории")
                    categories.append(v)
        if kind == "numeric":
            if bins[0].get("min") is not None or bins[-1].get("max") is not None:
                errors.append(f"{name}: крайние интервалы должны быть открытыми")
            if any(a.get("max") != b.get("min") for a, b in zip(bins, bins[1:])):
                errors.append(f"{name}: интервалы должны идти подряд без пропусков")
        elif not _finite_number(ch.get("default_points", 0)):
            errors.append(f"{name}: не заданы баллы по умолчанию")
    return errors
