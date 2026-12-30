"""Numerical/separation/point-in-time fixtures only; not bank validation."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from creditdss.api.methodology import model_out
from creditdss.models import Application, ScoringResult
from creditdss.scoring import pilot
from creditdss.services import quality_monitoring as qm


def _evidence():
    # Contract test, not a real or signed external attestation.
    return {"provenance": "verified_bank_holdout", "source_authorized": True,
            "exact_target_90dpd_12m": True, "point_in_time_verified": True,
            "evidence_sha256": "a"*64, "baseline_sha256": "b"*64, "candidate_sha256": "c"*64,
            "reference_start": "2022-01-01", "reference_end": "2022-12-31",
            "holdout_start": "2024-01-01", "holdout_end": "2024-12-31",
            "model_frozen_at": "2023-12-30", "baseline_declared_at": "2023-12-30",
            "observed_through": "2025-12-31", "client_disjoint_verified": True,
            "holdout_unused_verified": True, "same_holdout_verified": True, "baseline_id": "test_only",
            "n": 200, "bad": 100, "reference_n": 200, "slope": .8,
            "predicted_observed_ratio": 1.25, "psi": .1,
            "candidate_gini": .5, "baseline_gini": .5, "candidate_brier": .1, "baseline_brier": .1}


def _status(evidence):
    return {check["criterion"]: check["status"] for check in pilot.evidence_checks(evidence)}


def test_pilot_contract_inclusive_bounds():
    assert set(_status(_evidence()).values()) == {"pass"}
    e = dict(_evidence(), slope=1.2, predicted_observed_ratio=.8, psi=0)
    assert set(_status(e).values()) == {"pass"}


@pytest.mark.parametrize("changes,criterion", [
    ({"provenance": "demo_or_mixed"}, "provenance"),
    ({"source_authorized": False}, "provenance"),
    ({"exact_target_90dpd_12m": False}, "provenance"),
    ({"point_in_time_verified": False}, "provenance"),
    ({"reference_end": "2024-01-01"}, "independence"),
    ({"holdout_unused_verified": False}, "independence"),
    ({"observed_through": "2025-12-30"}, "independence"),
    ({"client_disjoint_verified": False}, "independence"),
    ({"model_frozen_at": "2024-01-01"}, "independence"),
    ({"baseline_declared_at": "2024-01-01"}, "baseline"),
    ({"same_holdout_verified": False}, "baseline"),
    ({"n": 199}, "sample"),
    ({"bad": 101}, "sample"),
    ({"reference_n": 199}, "sample"),
    ({"slope": .799999}, "slope"),
    ({"slope": 1.200001}, "slope"),
    ({"slope": float("nan")}, "slope"),
    ({"predicted_observed_ratio": .799999}, "predicted_observed_ratio"),
    ({"predicted_observed_ratio": 1.250001}, "predicted_observed_ratio"),
    ({"psi": .100001}, "psi"),
    ({"psi": -.0001}, "psi"),
    ({"candidate_gini": .499999}, "comparison"),
    ({"candidate_brier": .100001}, "comparison"),
])
def test_absolute_criteria_fail_closed(changes, criterion):
    assert _status(dict(_evidence(), **changes))[criterion] != "pass"


def test_research_metrics_cannot_manufacture_pilot_admission():
    m = NS(id=1, version=1, name="fixture", algorithm="scorecard", status="published",
           metrics=dict(_evidence(), bank_validation=True, calibration_fit={"slope": 1},
                        pilot_readiness={"status": "admitted", "admitted": True}),
           comment="", created_at=None, created_by=1, approved_by=None,
           approved_at=None, published_at=None, params={})
    response = model_out(m, {})
    assert "pilot_readiness" not in response["metrics"] and response["metrics"]["bank_validation"] is False
    status = response["pilot_readiness"]
    assert status["status"] == "blocked" and not status["admitted"] and not status["eligible_for_review"]
    assert {c["status"] for c in status["checks"]} == {"missing"}
    assert status["diagnostics"]["evidence"] is False
    assert not pilot.research_pilot_status({})["admitted"]


def _channel_records(channel, n=60, defaults=20, **kw):
    return [(NS(max_dpd_12m=100 if i < defaults else 0),
             NS(features={"channel": channel}, pd=.3 if i < defaults else .07,
                model_id=kw.get("model_id", 1), fallback=kw.get("fallback", False)))
            for i in range(n)]


def test_segment_uses_archived_pd_and_suppresses_small_complements():
    rows = [*_channel_records("office"), *_channel_records("online"),
            *_channel_records("hidden-value", model_id=2), *_channel_records("hidden-value", fallback=True)]
    report = qm.channel_quality(rows, 1)
    assert report["status"] == "evaluated"
    assert {r["segment"] for r in report["rows"]} == {"office", "online"}
    assert sum(r["n"] for r in report["rows"]) == 120
    assert all(r["gini"] == 1 for r in report["rows"])
    # Do not expose a complement from which a tiny unknown category is deducible.
    assert qm.channel_quality([*rows, *_channel_records("raw-private-value", n=1, defaults=0)], 1)["rows"] == []
    assert qm.channel_quality([*_channel_records("office"), *_channel_records("online", defaults=0)], 1)["rows"] == []


@pytest.mark.demo
def test_match_score_strictly_prior_and_requires_equal_recommendation(session):
    apps = session.query(Application).limit(5).all()
    stamp = datetime(2099, 1, 1)
    decisions = [NS(id=i+1, application_id=a.id, created_at=stamp, recommendation="approve") for i, a in enumerate(apps)]
    # clean prior, a future score, same-time ambiguous, mismatch, duplicate last timestamp.
    def score(i, dt, rec="approve", cls="A"):
        session.add(ScoringResult(application_id=apps[i].id, created_at=dt, recommendation=rec, risk_class=cls))
    score(0, stamp-timedelta(seconds=1))
    score(0, stamp+timedelta(seconds=1), rec="reject", cls="E")
    score(1, stamp-timedelta(seconds=1))
    score(1, stamp)
    score(2, stamp-timedelta(seconds=1), rec="reject")
    score(3, stamp-timedelta(seconds=1))
    score(3, stamp-timedelta(seconds=1), cls="B")
    score(4, stamp-timedelta(seconds=1), cls="B")
    score(4, stamp-timedelta(seconds=2), cls="A")  # ID/time disagree
    session.flush()
    matched = qm.matched_scores(session, decisions)
    assert set(matched) == {1}
    assert matched[1].risk_class == "A"


def test_disagreement_only_observed_category_or_less_restrictive_terms():
    d = NS(recommendation="approve", outcome="approve", amount=100, rate=5, comment="never disclose")
    score = NS(rec_amount=99, rec_rate=6)
    assert qm._disagreement(d, score) == "amount_and_rate"
    assert qm._disagreement(d, None) == "unmatched"
    d.outcome = "reject"
    assert qm._disagreement(d, score) == "category_changed"


def test_class_and_category_aggregation_and_suppression(monkeypatch):
    stamp = datetime(2020, 1, 1)
    final, issued, matched = [], [], {}
    for i, risk in enumerate(("A", "B")):
        for j in range(120):
            changed = j >= 60
            ident = i*120+j
            d = NS(id=ident, created_at=stamp, recommendation="approve",
                   outcome="approve_changed" if changed else "approve", amount=100, rate=5)
            final.append(d)
            issued.append((NS(issued_at=date(2020, 1, 2), max_dpd_12m=90 if j % 3 == 0 else 0), d))
            matched[ident] = NS(risk_class=risk, rec_amount=100, rec_rate=5)
    monkeypatch.setattr(qm, "matched_scores", lambda db, decisions: matched)
    report = qm.override_breakdown(None, final, issued)
    assert report["by_risk_class"]["status"] == "evaluated"
    assert all(r["n"] == 120 and r["rate"] == .5 for r in report["by_risk_class"]["rows"])
    assert report["by_disagreement"]["status"] == "evaluated"
    assert report["issued_by_risk_and_category"]["status"] == "evaluated"
    assert len(report["issued_by_risk_and_category"]["rows"]) == 4
    # Same-day issuance has no timestamp and cannot establish ordering.
    for loan, _ in issued:
        loan.issued_at = date(2020, 1, 1)
    assert qm.override_breakdown(None, final, issued)["issued_by_risk_and_category"]["rows"] == []
    # Small group and complements all suppressed.
    final.append(NS(id=999, recommendation="approve", outcome="approve", amount=None, rate=None))
    matched[999] = NS(risk_class="C", rec_amount=100, rec_rate=5)
    report = qm.override_breakdown(None, final, [])
    assert report["by_risk_class"]["rows"] == [] and report["by_disagreement"]["rows"] == []


@pytest.mark.demo
def test_new_fields_on_model_and_monitoring_api(client, login):
    headers = login("analyst")
    model = next(m for m in client.get("/api/models", headers=headers).json() if m["status"] == "published")
    assert model["pilot_readiness"]["admitted"] is False
    r = client.post("/api/models/monitoring", json={}, headers=headers)
    assert r.status_code == 200
    assert r.json()["pd_monitor"]["segments"]["status"] in ("evaluated", "suppressed")
    assert "breakdown" in r.json()["overrides"]
    rows = client.get("/api/models/monitoring", headers=login("head")).json()
    report = next(x for x in rows if x["period"] == r.json()["period"])
    assert report["pd_monitor"]["segments"] == r.json()["pd_monitor"]["segments"]
    assert report["overrides"]["breakdown"] == r.json()["overrides"]["breakdown"]
