"""Адаптеры внешних систем (ПР 7-8: АдаптерБКИ, АдаптерАБС; Р-4 — подключение источников через адаптеры).

Режим demo — встроенные имитаторы бюро кредитных историй и АБС: ответ строится детерминированно по паспорту,
поэтому для одного клиента он всегда одинаков. Режим http — запрос к API по адресу из параметров системы
в формате JSON (docs/INTEGRATION.md). Функции этого модуля не обращаются к БД: их можно вызывать параллельно.
"""
import hashlib
import math
import random
from dataclasses import dataclass

import httpx


class Unavailable(Exception):
    """Внешний сервис недоступен — запрос нужно повторить позже."""


@dataclass
class Subject:
    last_name: str
    first_name: str
    middle_name: str
    birth_date: str
    passport_series: str
    passport_number: str

    def seed(self, salt: str) -> int:
        key = f"{salt}:{self.passport_series}{self.passport_number}:{self.birth_date}"
        return int(hashlib.sha256(key.encode()).hexdigest()[:12], 16)


def _numbers(data: dict, integer: tuple[str, ...], monetary: tuple[str, ...], flags: tuple[str, ...]) -> dict:
    """Реальный ответ обязан содержать все поля. Отсутствие — не нулевой риск."""
    if not isinstance(data, dict):
        raise ValueError("JSON object required")
    result = dict(data)
    for k in (*integer, *monetary):
        raw = data[k]
        if isinstance(raw, bool) or raw is None:
            raise ValueError(k)
        v = float(raw)
        if not math.isfinite(v) or v < 0 or (k in integer and not v.is_integer()):
            raise ValueError(k)
        result[k] = int(v) if k in integer else v
    for k in flags:
        if type(data[k]) is not bool:
            raise ValueError(k)
    return result


def validate_integration_url(url: str) -> None:
    """Only operator-configured HTTPS origins may receive personal data."""
    from urllib.parse import urlsplit
    from ..config import get_settings

    def origin(value):
        if not isinstance(value, str) or any(ord(c) < 33 or ord(c) == 127 for c in value) or chr(92) in value:
            raise ValueError("Invalid integration address")
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError("Invalid integration address")
        return parsed.scheme, parsed.hostname.lower(), parsed.port or 443

    permitted = {origin(item.strip()) for item in get_settings().integration_allowed_origins.split(",") if item.strip()}
    if origin(url) not in permitted:
        raise ValueError("Integration origin is not approved")


# ---------------------------------------------------------------- БКИ

def bki_report(subject: Subject, consent: dict, mode: str = "demo", url: str = "", failure_rate: float = 0.0,
               timeout: float = 20.0) -> dict | None:
    """Кредитный отчёт или None, если субъект в бюро не найден. Unavailable — сервис недоступен (С-3)."""
    if mode == "http":
        try:
            validate_integration_url(url)
            r = httpx.post(url, json={"subject": subject.__dict__, "consent": consent}, timeout=timeout, trust_env=False, follow_redirects=False)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            raw = r.json()
            d = _numbers(raw, ("loans_count","active_loans","max_dpd","current_dpd","dpd30_12m",
                               "inquiries_6m","history_months"), ("total_debt","monthly_payments"), ("bankruptcy",))
            if d["active_loans"] > d["loans_count"] or d["current_dpd"] > d["max_dpd"]:
                raise ValueError("inconsistent credit report")
            out = _normalize_report(d)
            out["raw"] = raw
            return out
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError) as e:
            # В журнале только класс проблемы, не URL, содержимое ответа и персональные данные.
            raise Unavailable("БКИ: недоступный или неполный ответ") from e
    if failure_rate and random.random() < failure_rate:
        raise Unavailable("БКИ: сервис временно недоступен (имитация)")
    return demo_bki(subject)


def _normalize_report(d: dict) -> dict:
    keys = ("loans_count", "active_loans", "total_debt", "monthly_payments", "max_dpd", "current_dpd",
            "dpd30_12m", "inquiries_6m", "history_months", "bankruptcy")
    out = {k: d.get(k, 0) for k in keys}
    out["bankruptcy"] = bool(d.get("bankruptcy", False))
    out["raw"] = d
    return out


def demo_bki(subject: Subject) -> dict | None:
    rnd = random.Random(subject.seed("bki"))
    if rnd.random() < 0.08:          # у части клиентов кредитной истории нет
        return None
    risky = rnd.random() < 0.18
    history = rnd.randint(6, 180)
    loans = rnd.randint(1, 8)
    active = min(loans, rnd.choice([0, 1, 1, 2, 2, 3, 4]) + (1 if risky and rnd.random() < 0.5 else 0))
    payments = sum(rnd.choice([3000, 5000, 8000, 12000, 18000, 25000]) for _ in range(active))
    debt = payments * rnd.randint(8, 30)
    max_dpd = rnd.choice([0, 0, 0, 0, 5, 15, 35, 95]) if not risky else rnd.choice([0, 15, 35, 65, 95, 120])
    current = rnd.choice([0] * 12 + [10, 35]) if risky else 0
    dpd30 = 0 if max_dpd < 30 else rnd.choice([0, 1, 1, 2, 3]) if risky else rnd.choice([0, 0, 1])
    inquiries = rnd.choice([0, 1, 1, 2, 2, 3, 4, 6]) + (rnd.randint(2, 6) if risky else 0)
    report = {"loans_count": loans, "active_loans": active, "total_debt": debt, "monthly_payments": payments,
              "max_dpd": max_dpd, "current_dpd": current, "dpd30_12m": dpd30, "inquiries_6m": inquiries,
              "history_months": history, "bankruptcy": risky and rnd.random() < 0.05,
              "bureau": "Имитатор БКИ"}
    return _normalize_report(report)


# ---------------------------------------------------------------- АБС

def abs_client(subject: Subject, mode: str = "demo", url: str = "", timeout: float = 20.0) -> dict:
    """Данные о клиенте в Банке: счета, зарплатные поступления, действующие кредиты (С-4)."""
    if mode == "http":
        try:
            validate_integration_url(url)
            r = httpx.post(url, json={"subject": subject.__dict__}, timeout=timeout, trust_env=False, follow_redirects=False)
            r.raise_for_status()
            raw = r.json()
            d = _numbers(raw, ("client_since_months","accounts_count","bank_loans_count"),
                         ("salary_avg","deposits_balance","bank_monthly_payments"), ("is_client","salary_project"))
            out = _normalize_abs(d)
            out["raw"] = raw
            return out
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError) as e:
            raise Unavailable("АБС: недоступный или неполный ответ") from e
    return demo_abs(subject)


def _normalize_abs(d: dict) -> dict:
    out = {"is_client": bool(d.get("is_client", False)), "salary_project": bool(d.get("salary_project", False))}
    for k in ("client_since_months", "accounts_count", "bank_loans_count"):
        out[k] = int(d.get(k) or 0)
    for k in ("salary_avg", "deposits_balance", "bank_monthly_payments"):
        out[k] = float(d.get(k) or 0)
    out["raw"] = d
    return out


def demo_abs(subject: Subject) -> dict:
    rnd = random.Random(subject.seed("abs"))
    if rnd.random() < 0.55:
        return _normalize_abs({"is_client": False, "system": "Имитатор АБС"})
    salary = rnd.random() < 0.5
    return _normalize_abs({
        "is_client": True, "client_since_months": rnd.randint(1, 120), "salary_project": salary,
        "salary_avg": rnd.choice([35000, 45000, 60000, 80000, 110000, 150000]) if salary else 0,
        "accounts_count": rnd.randint(1, 4), "deposits_balance": rnd.choice([0, 0, 15000, 50000, 200000, 600000]),
        "bank_loans_count": rnd.choice([0, 0, 1, 2]), "bank_monthly_payments": rnd.choice([0, 0, 6000, 12000]),
        "system": "Имитатор АБС",
    })


def issue_operation_id(number: str) -> str:
    # Preserve the existing key for all previously attempted operations.
    return hashlib.sha256(("creditdss:issue:" + number).encode("utf-8")).hexdigest()


def abs_send_approved(payload: dict, mode: str = "demo", url: str = "", timeout: float = 20.0,
                      *, operation_id: str | None = None) -> str:
    """Передача одобренной заявки в АБС для оформления договора. Возвращает номер договора."""
    if mode == "http":
        try:
            # Стабильный идентификатор операции: АБС должна вернуть тот же договор при повторе.
            key = operation_id or issue_operation_id(payload["number"])
            validate_integration_url(url)
            r = httpx.post(url.rstrip("/") + "/contracts", json=payload, timeout=timeout, trust_env=False, follow_redirects=False,
                           headers={"Idempotency-Key": key})
            r.raise_for_status()
            raw = r.json()
            number = raw["contract_number"]
            if not isinstance(number, str) or not number.strip() or len(number) > 40 or number != number.strip():
                raise ValueError("Invalid contract number")
            return number
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            raise Unavailable("АБС: договор не подтверждён; требуется повтор или сверка") from e
    return "КД-" + payload["number"].removeprefix("КЗ-")


# ---------------------------------------------------------------- проверки

def verify(subject: Subject, stoplist: list[dict]) -> dict[str, tuple[bool, str]]:
    """Проверка паспорта по базе недействительных паспортов, перечня Росфинмониторинга и внутреннего
    стоп-листа (ПР 5-6, работа 2.3). stoplist — записи таблицы stoplist."""
    full = f"{subject.last_name} {subject.first_name} {subject.middle_name}".strip().lower()
    result = {"passport": (True, "паспорт действителен"), "rosfin": (True, "в перечне не найден"),
              "stoplist": (True, "в стоп-листе не найден")}
    keys = {"invalid_passport": "passport", "rosfin": "rosfin", "internal": "stoplist"}
    for e in stoplist:
        key = keys.get(e["source"])
        if key is None:
            continue
        by_passport = e["passport_series"] and e["passport_series"] == subject.passport_series \
            and e["passport_number"] == subject.passport_number
        by_name = e["source"] != "invalid_passport" and e["full_name"] and e["full_name"].strip().lower() == full \
            and (not e.get("birth_date") or e["birth_date"] == subject.birth_date)
        if by_passport or by_name:
            text = {"passport": "паспорт в базе недействительных паспортов", "rosfin": "найден в перечне Росфинмониторинга",
                    "stoplist": "найден во внутреннем стоп-листе Банка"}[key]
            result[key] = (False, f"{text}: {e['reason']}" if e.get("reason") else text)
    return result
