"""Numerical and persisted fixture regressions for T03; not financial validation."""
import math
from datetime import datetime

import pytest

from creditdss.models import Application, MonitoringReport, ScoringModel, ScoringResult
from creditdss.scoring import metrics, scorecard
from creditdss.services import stability


def test_t03_exact_reference_constant_and_many_discrete_scores():
    params = scorecard.default_params()
    constant = [scorecard.pd_from_score(params, 600)] * 100
    discrete = [scorecard.pd_from_score(params, s) for s in range(500, 700, 5)] * 100
    for population in (constant, discrete):
        # The old implementation rounded only one cohort and sampled 2000.
        ref = metrics.psi_reference(population)
        assert ref["n"] == len(population)
        assert metrics.psi_compare(ref, list(reversed(population)))["value"] == 0
        assert metrics.psi_compare(ref, population * 10)["value"] == 0
        assert len(ref["edges"]) == len(set(ref["edges"]))
        assert sum(ref["counts"]) == len(population)
    ref = metrics.psi_reference(constant)
    assert metrics.psi_compare(ref, [constant[0] + .02] * 100)["value"] > .25
    assert metrics.psi_compare(ref, [constant[0] / 2] * 100)["value"] > .25


def test_ties_independent_expected_and_empty():
    ref = metrics.psi_reference([.1] * 50 + [.2] * 50)
    # Independent formula: mass moves from .1 bin to .2 bin. No tie is split.
    expected = (.25 - .5) * math.log(.25 / .5) + (.75 - .5) * math.log(.75 / .5)
    result = metrics.psi_compare(ref, [.1] * 25 + [.2] * 75)
    assert ref["edges"] == [100000, 200000, 200001]
    assert ref["counts"] == [0, 50, 50, 0]
    assert result["counts"] == [0, 25, 75, 0]
    assert result["value"] == pytest.approx(expected, abs=1e-12)
    assert metrics.psi_compare(ref, [])["status"] == "insufficient_data"
    assert metrics.psi_compare(metrics.psi_reference([]), [.2])["value"] is None
    assert metrics.psi_compare(dict(ref, edges=[100000, 100000]), [.2])["status"] == "incompatible_reference"


@pytest.mark.demo
def test_t03_persisted_reference_monitor_api(session, client, login):
    # Private disposable DB. Reuse fixture application ids only; insert scores
    # long before the demo dates, using identical historical snapshots.
    m = session.query(ScoringModel).filter_by(status="published").one()
    sr = session.query(ScoringResult).filter(ScoringResult.pd.isnot(None)).first()
    features = sr.features
    p = scorecard.pd_from_score(m.params, scorecard.score(m.params, features)[0])
    ids = [aid for (aid,) in session.query(Application.id).order_by(Application.id).limit(200)]
    def add(aid, when, model_id=m.id, fallback=False, pd=round(p, 5), score=600):
        session.add(ScoringResult(application_id=aid, model_id=model_id, created_at=when,
                                  fallback=fallback, pd=pd, score=score,
                                  features=features, recommendation="approve"))
    reference_date, current_date = datetime(2010, 1, 2), datetime(2010, 2, 2)
    for aid in ids[:100]:
        add(aid, reference_date)
        add(aid, current_date)  # cross-window repeat, not a new applicant
    for aid in ids[100:]:
        add(aid, datetime(2010, 2, 1), fallback=True)
        for _ in range(10):
            add(aid, current_date)
    session.commit()
    ref = stability.make_reference(session, m, datetime(2010, 1, 1), datetime(2010, 2, 1))
    assert ref["retrospective"]["n"] == 100
    m.metrics = {**m.metrics, stability.REFERENCE_KEY: ref}
    session.commit()
    session.expire_all()
    assert session.get(ScoringModel, m.id).metrics[stability.REFERENCE_KEY] == ref
    headers = login("analyst")
    response = client.post("/api/models/monitoring", json={"period": "2010-02"}, headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    st = result["stability"]
    assert st["reference"] == ref
    assert result["psi"] == 0 == st["actual"]["value"]
    assert st["n_scored"] == result["n_scored"] == 100
    assert st["complete_calls"] == 1100 and st["repeat_calls"] == 1000 and st["calls"] == 1200
    assert st["retrospective"]["n"] == st["actual"]["n"] == 100
    get = client.get("/api/models/monitoring", headers=headers).json()
    assert next(row for row in get if row["period"] == "2010-02")["stability"] == st
    # Explicitly compare a distinct recorded-PD distribution to prove that
    # actual monitoring cannot silently be replaced with retrospective PD.
    session.query(ScoringResult).filter(
        ScoringResult.application_id.in_(ids[100:]), ScoringResult.created_at == current_date
    ).update({"pd": p + (1 - p) / 2}, synchronize_session=False)
    session.commit()
    divergent = stability.comparison(session, m, datetime(2010, 2, 1), datetime(2010, 3, 1))
    assert divergent["retrospective"]["value"] == 0
    assert divergent["actual"]["value"] > .25
    assert stability.comparison(session, m, datetime(2010, 1, 1), datetime(2010, 2, 1))["retrospective"]["status"] == "overlapping_reference"
    assert stability.comparison(session, m, datetime(2010, 3, 1), datetime(2010, 4, 1))["retrospective"]["status"] == "insufficient_data"
    # Legacy stored report retains its numeric measurement for audit, but
    # must not look like a validated current PSI.
    session.add(MonitoringReport(period="2010-01", model_id=m.id, psi=18.4188,
                                 n_scored=100, details={"psi_status": "action"}))
    session.commit()
    rows = client.get("/api/models/monitoring", headers=headers).json()
    old = next(row for row in rows if row["period"] == "2010-01")
    assert old["psi_status"] == "legacy_report" and old["stability"]["historical_psi"] == 18.4188
    # Legacy data does not become a valid baseline by silently rounding.
    session.expire_all()
    m.metrics = {k: v for k, v in m.metrics.items() if k != stability.REFERENCE_KEY}
    m.metrics = {**m.metrics, "reference_pd": [round(p, 6)] * 100}
    session.commit()
    result = client.post("/api/models/monitoring", json={"period": "2010-02"}, headers=headers).json()
    assert result["psi"] is None and result["psi_status"] == "legacy_reference"
    session.expire_all()
    reports = session.query(MonitoringReport).filter_by(period="2010-02").order_by(MonitoringReport.id).all()
    assert len(reports) == 2 and reports[0].psi == 0 and reports[1].psi is None


@pytest.mark.demo
def test_new_validation_preserves_separation(session, client, login):
    m = session.query(ScoringModel).filter_by(status="candidate").first()
    response = client.post(f"/api/models/{m.id}/validate", json={}, headers=login("analyst"))
    assert response.status_code == 200, response.text
    out = response.json()
    ref = out["metrics"][stability.REFERENCE_KEY]
    assert ref["retrospective"]["n"] > 10 and ref["actual"]["n"] == 0
    assert out["pilot_readiness"]["admitted"] is False
    session.expire_all()
    assert session.get(ScoringModel, m.id).metrics[stability.REFERENCE_KEY] == ref
