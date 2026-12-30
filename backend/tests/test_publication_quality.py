"""CreditDSS research gate: no claims about real-world loan quality."""
import copy
import math

import pytest

from creditdss.models import ScoringModel
from creditdss.services.methodology import _comparison_failure

pytestmark = pytest.mark.demo


@pytest.mark.parametrize("changes, expected", [
    ({}, None),
    ({"candidate_gini": .61, "candidate_brier": .08}, None),
    ({"candidate_brier": .100001}, "Brier"),
    ({"candidate_gini": .5999}, "Gini"),
    ({"candidate_brier": None}, "Неполная"),
    ({"candidate_brier": math.nan}, "Неполная"),
    ({"candidate_brier": -.01}, "Некорректные"),
])
def test_comparison_fails_closed(changes, expected):
    gate = {"candidate_gini": .6, "baseline_gini": .6,
            "candidate_brier": .1, "baseline_brier": .1, **changes}
    reason = _comparison_failure(gate)
    assert (reason is None) if expected is None else (expected in reason)


def _identical(client, login):
    headers = login("analyst")
    models = client.get("/api/models", headers=headers).json()
    current = next(m for m in models if m["status"] == "published")
    candidate = client.post("/api/models", headers=headers, json={"source_id": current["id"]}).json()
    model_id = candidate["id"]
    result = client.post(f"/api/models/{model_id}/validate", headers=headers, json={})
    assert result.status_code == 200, result.text
    return model_id, result.json()["metrics"], headers


def test_identical_gini_worse_brier_is_rejected(client, login, session):
    model_id, initial, headers = _identical(client, login)
    assert initial["publication_gate"]["blocked_reason"] is None
    model = session.get(ScoringModel, model_id)
    params = copy.deepcopy(model.params)
    # Intercept-only change preserves ranking; forcing probabilities near zero
    # worsens Brier for this deliberately underpredicted demo fixture.
    params["base_odds"] = 1_000_000
    put = client.put(f"/api/models/{model_id}", headers=headers, json={"params": params})
    assert put.status_code == 200, put.text
    checked = client.post(f"/api/models/{model_id}/validate", headers=headers, json={})
    assert checked.status_code == 200, checked.text
    gate = checked.json()["metrics"]["publication_gate"]
    assert abs(gate["candidate_gini"] - gate["baseline_gini"]) < 1e-12
    assert gate["candidate_brier"] > gate["baseline_brier"]
    denied = client.post(f"/api/models/{model_id}/submit", headers=headers)
    assert denied.status_code == 400 and "Brier" in denied.json()["detail"]


def test_changed_baseline_blocks_approved_candidate(client, login, session):
    model_id, initial, headers = _identical(client, login)
    assert client.post(f"/api/models/{model_id}/submit", headers=headers).status_code == 200
    assert client.post(f"/api/models/{model_id}/approve", headers=login("head"),
                       json={"approve": True}).status_code == 200
    assert client.post(f"/api/models/{model_id}/validate", headers=headers, json={}).status_code == 409
    # Simulate another version becoming current before publication.
    other, _, _ = _identical(client, login)
    assert client.post(f"/api/models/{other}/submit", headers=headers).status_code == 200
    assert client.post(f"/api/models/{other}/approve", headers=login("head"),
                       json={"approve": True}).status_code == 200
    assert client.post(f"/api/models/{other}/publish", headers=headers).status_code == 200
    denied = client.post(f"/api/models/{model_id}/publish", headers=headers)
    assert denied.status_code == 400 and "изменилась" in denied.json()["detail"]


def test_legacy_candidate_requires_revalidation(client, login, session):
    model_id, initial, headers = _identical(client, login)
    session.expire_all()
    model = session.get(ScoringModel, model_id)
    model.metrics = {k: v for k, v in model.metrics.items() if k != "publication_gate"}
    session.commit()
    assert client.post(f"/api/models/{model_id}/submit", headers=headers).status_code == 400
