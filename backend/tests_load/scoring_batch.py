"""Local-only Locust scenario using an explicitly disposable fixture database."""
import os
from urllib.parse import urlparse

from locust import HttpUser, between, task


class ScoringUser(HttpUser):
    wait_time = between(.15, .35)

    def on_start(self):
        if urlparse(self.host or '').hostname not in {'localhost', '127.0.0.1', '::1'}:
            raise RuntimeError('Only a local disposable test server is supported')
        self.ids = [int(i) for i in os.environ['SCORING_TEST_IDS'].split(',')]
        if not 1 <= len(self.ids) <= 32:
            raise ValueError('Provide 1–32 IDs from the disposable fixture')
        self.headers = {'X-Service-Key': os.environ['SCORING_TEST_KEY']}

    @task
    def batch(self):
        with self.client.post('/score/batch', json={'application_ids': self.ids}, headers=self.headers,
                              name='/score/batch', catch_response=True, timeout=10) as r:
            if r.status_code != 200:
                r.failure(f'HTTP {r.status_code}')
                return
            try:
                items = r.json()['results']
                if [x['application_id'] for x in items] != self.ids or not all(x['status'] == 'ok' for x in items):
                    raise ValueError('Result order or status differs')
            except (ValueError, KeyError, TypeError):
                r.failure('Invalid batch response')
