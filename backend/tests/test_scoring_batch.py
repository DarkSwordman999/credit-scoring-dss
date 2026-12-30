"""Параллельная оценка: изоляция, порядок, ограничение и исходный контракт."""
import threading
import time

from fastapi.testclient import TestClient

from creditdss import scoring_service
from creditdss.config import get_settings
from creditdss.errors import NotFound
from factories import application_body
from test_applications import clean_bureau


def test_real_batch_identical_to_single(client, login, monkeypatch, clean_bureau):
    monkeypatch.setattr(get_settings(), 'scoring_key', 'batch-test')
    ids = []
    for _ in range(3):
        r = client.post('/api/applications', json=application_body(), headers=login('officer'))
        assert r.status_code == 200
        ids.append(r.json()['id'])
        registered = client.post(f'/api/applications/{ids[-1]}/register', headers=login('officer'))
        assert registered.status_code == 200 and registered.json()['status'] == 'review'
    key = {'X-Service-Key': 'batch-test'}
    order = [ids[2], 999999, ids[0], ids[1], ids[0]]
    with TestClient(scoring_service.app) as api:
        singles = {i: api.post('/score', json={'application_id': i}, headers=key).json() for i in ids}
        r = api.post('/score/batch', json={'application_ids': order}, headers=key)
        assert r.status_code == 200
        results = r.json()['results']
        assert [x['application_id'] for x in results] == order
        assert results[1] == {'application_id': 999999, 'status': 'error', 'code': 404}
        for item in (results[0], *results[2:]):
            assert item['status'] == 'ok'
            assert {k:v for k,v in item['result'].items() if k != 'duration_ms'} == {
                k:v for k,v in singles[item['application_id']].items() if k != 'duration_ms'}


def test_batch_bounded_and_partial_failure(session, monkeypatch):
    monkeypatch.setattr(get_settings(), 'scoring_key', 'batch-test')
    monkeypatch.setattr(get_settings(), 'scoring_batch_workers', 2)
    lock = threading.Lock()
    active = peak = 0

    def evaluate(i):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(.025)  # управляемая тестовая нагрузка, не benchmark
            if i == 2:
                raise NotFound('private')
            if i == 4:
                raise RuntimeError('private')
            return {'value': i}
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(scoring_service, '_evaluate', evaluate)
    with TestClient(scoring_service.app) as api:
        r = api.post('/score/batch', json={'application_ids': list(range(10))}, headers={'X-Service-Key': 'batch-test'})
        assert r.status_code == 200 and peak == 2 and active == 0
        results = r.json()['results']
        assert [x['application_id'] for x in results] == list(range(10))
        assert results[2]['code'] == 404 and results[4]['code'] == 500
        assert 'private' not in r.text and all(results[i]['status'] == 'ok' for i in range(10) if i not in (2,4))


def test_batch_requires_key_and_bounded_input(session, monkeypatch):
    monkeypatch.setattr(get_settings(), 'scoring_key', 'batch-test')
    with TestClient(scoring_service.app) as api:
        assert api.post('/score/batch', json={'application_ids': [1]}).status_code == 401
        for ids in ([], list(range(33))):
            assert api.post('/score/batch', json={'application_ids': ids}, headers={'X-Service-Key': 'batch-test'}).status_code == 422
        monkeypatch.setattr(get_settings(), 'scoring_key', '')
        assert api.post('/score/batch', json={'application_ids': [1]}).status_code == 503
