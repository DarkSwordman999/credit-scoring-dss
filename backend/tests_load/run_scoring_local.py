"""Build a disposable SQLite fixture with 12 draft applications for the local Locust scenario."""
import argparse
import os
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--dir', type=Path, required=True, help='new, empty directory for disposable fixture')
    a = p.parse_args()
    root = a.dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if list(root.iterdir()):
        raise SystemExit('Refuse to use a nonempty directory')
    os.environ.update(CREDITDSS_ENVIRONMENT='development', CREDITDSS_DATABASE_URL=f'sqlite:///{(root / "fixture.db").as_posix()}',
                      CREDITDSS_DATA_DIR=str(root), CREDITDSS_RATE_LIMIT_ENABLED='false', CREDITDSS_SCHEDULER_ENABLED='false')
    from creditdss import db, migrate
    from creditdss.bootstrap import ensure_base
    from creditdss.models import User
    from creditdss.security import hash_password
    from creditdss.main import create_app
    from fastapi.testclient import TestClient
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
    from factories import application_body
    migrate.upgrade()
    db.configure()
    with db.session() as s:
        ensure_base(s)
        s.add(User(login='load-test', full_name='Fixture', role='credit_officer', password_hash=hash_password('local-test-only')))
        s.commit()
    with TestClient(create_app()) as api:
        r = api.post('/api/auth/token', data={'username': 'load-test', 'password': 'local-test-only'})
        r.raise_for_status()
        headers = {'Authorization': 'Bearer ' + r.json()['access_token']}
        ids = []
        for _ in range(12):
            r = api.post('/api/applications', json=application_body(), headers=headers)
            r.raise_for_status()
            ids.append(r.json()['id'])
    (root / 'ids.txt').write_text(','.join(map(str, ids)), encoding='ascii')


if __name__ == '__main__':
    main()
