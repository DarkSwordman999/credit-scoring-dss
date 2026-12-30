"""CI-only: actual API container → scoring container → PostgreSQL regression.

Run with temporary Compose fixtures seeded, never production/staging. No
direct fixture identifiers or request/response data are printed.
"""
from datetime import date, timedelta
import os

import httpx
from sqlalchemy.engine import make_url

from creditdss import appsettings, db
from creditdss.config import get_settings
from creditdss.models import Client, ScoringResult
from creditdss.services import integration

settings = get_settings()
if (os.getenv("CREDITDSS_DISPOSABLE_SCORE_TEST") != "1" or settings.environment == "production"
        or settings.scoring_url != "http://scoring:8001"
        or make_url(settings.db_url).host != "db"):
    raise SystemExit("Only the disposable Compose CI stack is allowed")

# Pick a deterministic unused technical passport with both active obligation and
# current arrears in the demo BKI adapter. This is not a dataset/model metric.
born = "1985-01-01"
series = "7098"
with db.session() as s:
    st = appsettings.all_(s)
    if st["bki_mode"] != "demo" or st["abs_mode"] != "demo":
        raise SystemExit("Only demo adapters are allowed")
    for n in range(980000, 990000):
        number = str(n)
        if s.query(Client).filter_by(passport_series=series, passport_number=number).first():
            continue
        subject = integration.Subject("Проверочный", "Сценарий", "Скоринга", born, series, number)
        report = integration.demo_bki(subject)
        if report and report["current_dpd"] > 0 and report["monthly_payments"] > 0:
            break
    else:
        raise SystemExit("No disposable test case found")

today = date.today()
body = {
    "client": {"last_name": "Проверочный", "first_name": "Сценарий", "middle_name": "Скоринга",
               "birth_date": born, "passport_series": series, "passport_number": number,
               "passport_issued": "2010-01-01", "citizenship": "РФ",
               "reg_address": "Техническая фикстура CI", "phone": "+7 900 000-00-00", "email": ""},
    "employment": {"employment_type": "employee", "employer": "CI", "position": "CI",
                   "experience_months": 60, "income_confirmed": 120000},
    "application": {"product_id": 1, "amount": 300000, "term_months": 36,
                    "channel": "office", "education": "higher", "housing": "own"},
    "consents": [{"kind": k, "signed_at": today.isoformat(),
                  "valid_until": (today + timedelta(days=30)).isoformat()} for k in ("pd", "bki")],
}
with httpx.Client(base_url="http://127.0.0.1:8000", timeout=40, trust_env=False) as api:
    auth = api.post("/api/auth/token", data={"username": "officer", "password": "demo"})
    auth.raise_for_status()
    auth_headers = {"Authorization": "Bearer " + auth.json()["access_token"]}
    created = api.post("/api/applications", json=body, headers=auth_headers)
    created.raise_for_status()
    draft = created.json()
    aid = draft["id"]
    revision = draft["revision_id"]
    assert type(revision) is int and revision > 0
    # Registration must bind the freshly reviewed revision. A stale/missing
    # revision is rejected without creating a score or consuming the draft.
    stale = api.post(f"/api/applications/{aid}/register", headers=auth_headers)
    assert stale.status_code == 409
    registered = api.post(f"/api/applications/{aid}/register",
                          params={"expected_revision_id": revision}, headers=auth_headers)
    registered.raise_for_status()
    score = registered.json()["scoring"]
    assert score["recommendation"] == "reject" and score["pd"] is None
    assert "SF04" in [sf["code"] for sf in score["stop_factors"]] and score["fallback"] is False
with db.session() as s:
    result = s.query(ScoringResult).filter_by(application_id=aid).one()
    assert result.features["current_dpd"] == report["current_dpd"]
    assert result.features["monthly_payments"] == report["monthly_payments"]
    assert result.recommendation == "reject" and result.pd is None and not result.fallback
    persisted = result.features
# Legacy path sees now-committed dossier and must agree, no internal data printed.
legacy = httpx.post(settings.scoring_url + "/score", json={"application_id": aid},
                    headers={"X-Service-Key": settings.scoring_key}, timeout=15, trust_env=False)
legacy.raise_for_status()
assert legacy.json()["features"] == persisted and legacy.json()["recommendation"] == "reject"
print("Primary scoring: complete transaction snapshot, SF04 and obligations preserved; no reserve fallback")
