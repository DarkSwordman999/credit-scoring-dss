"""Regression cases for configuration arithmetic and the fail-closed boundary."""
import math
from types import SimpleNamespace

import httpx
import pytest

from creditdss.errors import DomainError
from creditdss.scoring import engine, scorecard
from creditdss.services import scoring_client, methodology
from test_scoring import dossier, SF, DEFAULT_CLASSES, MATRIX


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(base_odds=float("nan")),
    lambda p: p.update(pdo=float("inf")),
    lambda p: p.update(base_points=True),
    lambda p: p["characteristics"][0]["bins"][0].update(points=float("inf")),
    lambda p: p["characteristics"].append(p["characteristics"][0]),
    lambda p: p["characteristics"][0].update(type="invalid"),
    lambda p: p["characteristics"][-3]["bins"].append(p["characteristics"][-3]["bins"][0]),
    lambda p: p["characteristics"][0]["bins"][0].update(max=float("nan")),
    lambda p: p["characteristics"][-3].update(default_points=float("inf")),
    lambda p: p["characteristics"][0]["bins"].insert(1, {"min":23, "max":23, "points":0, "text":"x"}),
])
def test_bad_configuration_rejected_at_compute(mutate):
    p = scorecard.default_params()
    mutate(p)
    assert scorecard.validate(p)
    with pytest.raises(DomainError, match="Оценка недоступна") as err:
        engine.evaluate(dossier(), p, SF, DEFAULT_CLASSES, MATRIX)
    assert err.value.status == 422


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_bad_incoming_numeric_values_not_scored(value):
    with pytest.raises(DomainError, match="Оценка недоступна"):
        engine.evaluate(dossier(employment={"income_confirmed": value}),
                        scorecard.default_params(), SF, DEFAULT_CLASSES, MATRIX)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 1e10, -1e10, True])
def test_pd_rejects_nonrepresentable_scores(value):
    with pytest.raises(ValueError):
        scorecard.pd_from_score(scorecard.default_params(), value)


def test_pd_valid_values_bitwise_identical():
    p = scorecard.default_params()
    for s in range(295, 720):
        historical = 1 / (1 + p["base_odds"] * 2 ** ((s - p["base_score"]) / p["pdo"]))
        assert scorecard.pd_from_score(p, s) == historical


def test_remote_invalid_input_never_falls_back(monkeypatch, client, login, session):
    from factories import application_body
    aid = client.post("/api/applications", json=application_body(), headers=login("officer")).json()["id"]
    assert client.post(f"/api/applications/{aid}/register", headers=login("officer")).status_code == 200
    monkeypatch.setattr(scoring_client.get_settings(), "scoring_url", "http://scoring")
    monkeypatch.setattr(scoring_client.get_settings(), "scoring_key", "test-key")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(422))
    monkeypatch.setattr(scoring_client, "fallback", lambda *a: pytest.fail("unexpected fallback"))
    with pytest.raises(DomainError, match="Оценка недоступна") as err:
        scoring_client.score(session, aid)
    assert err.value.status == 422


def test_invalid_config_cannot_be_activated(monkeypatch):
    bad = scorecard.default_params()
    bad.update(base_odds=float("nan"))
    monkeypatch.setattr(methodology, "published", lambda *a: pytest.fail("mutating old policy"))
    with pytest.raises(DomainError):
        methodology._make_current(None, None, SimpleNamespace(params=bad), "Тест")
