"""Миграция без потери истории на SQLite и PostgreSQL (CI)."""
import pytest
from alembic import command
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError

from creditdss import db, migrate
from creditdss.models import Application, ApplicationActiveClient
from factories import application_body


def test_preserve_conflict_and_reject_new_admissions(client, login, db_url):
    h = login("officer")
    body = application_body()
    a = client.post("/api/applications", json=body, headers=h).json()
    b = client.post("/api/applications", json=application_body(), headers=h).json()
    cfg = migrate.alembic_config(db_url)
    db.engine().dispose()
    cfg.attributes["allow_disposable_audit_chain_downgrade"] = True  # ephemeral fixture only
    command.downgrade(cfg, "0001")
    with db.engine().begin() as conn:
        old = conn.execute(select(Application.__table__).where(Application.id == a["id"])).mappings().one()
        clone = dict(old)
        clone.pop("id")
        clone["number"] = old["number"].rsplit("-", 1)[0] + "-000900"
        clone["status"] = "registered"
        legacy_id = conn.execute(insert(Application).values(**clone).returning(Application.id)).scalar_one()
        before = conn.execute(select(Application.__table__).order_by(Application.id)).mappings().all()
    db.engine().dispose()
    command.upgrade(cfg, "head")
    with db.engine().connect() as conn:
        after = conn.execute(select(Application.__table__).order_by(Application.id)).mappings().all()
        assert before == after
        assert conn.execute(select(ApplicationActiveClient.active_count).where(
            ApplicationActiveClient.client_id == old["client_id"])).scalar_one() == 2

    assert client.post("/api/applications", json=body, headers=h).status_code == 409
    assert client.put(f"/api/applications/{a['id']}", json=body, headers=h).status_code == 200
    assert client.put(f"/api/applications/{b['id']}", json=body, headers=h).status_code == 409
    # Вставка напрямую, перенос и реактивация не могут обойти защиту.
    clone["number"] = old["number"] + "-new"
    for stmt in (insert(Application).values(**clone),
                 update(Application).where(Application.id == b["id"]).values(client_id=old["client_id"])):
        with pytest.raises(IntegrityError), db.engine().begin() as conn:
            conn.execute(stmt)
    with db.engine().begin() as conn:
        conn.execute(update(Application).where(Application.id == legacy_id).values(status="rejected"))
    assert client.post("/api/applications", json=body, headers=h).status_code == 409
    with pytest.raises(IntegrityError), db.engine().begin() as conn:
        conn.execute(update(Application).where(Application.id == legacy_id).values(status="draft"))
    with db.engine().begin() as conn:
        conn.execute(update(Application).where(Application.id == a["id"]).values(status="client_refused"))
    assert client.post("/api/applications", json=body, headers=h).status_code == 200
    with db.engine().connect() as conn:
        assert conn.execute(select(ApplicationActiveClient.active_count).where(
            ApplicationActiveClient.client_id == old["client_id"])).scalar_one() == 1


def test_upgrade_original_0003_schema(client, login, db_url):
    result = client.post("/api/applications", json=application_body(), headers=login("officer"))
    assert result.status_code == 200
    cfg = migrate.alembic_config(db_url)
    db.engine().dispose()
    cfg.attributes["allow_disposable_audit_chain_downgrade"] = True  # ephemeral fixture only
    command.downgrade(cfg, "0001")
    # Имитация схемы старой редакции 0002/0003: UNIQUE уже установлен.
    with db.engine().begin() as conn:
        conn.execute(text("CREATE UNIQUE INDEX uq_application_active_client ON applications(client_id) "
                          "WHERE status NOT IN ('rejected', 'issued', 'client_refused')"))
    command.stamp(cfg, "0002")
    command.upgrade(cfg, "head")
    with db.engine().connect() as conn:
        assert conn.execute(select(ApplicationActiveClient.active_count)).scalar_one() == 1
        assert conn.execute(select(Application.id)).scalar_one() == result.json()["id"]


def test_database_guard_concurrent_insert(client, login, db_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    result = client.post("/api/applications", json=application_body(), headers=login("officer"))
    assert result.status_code == 200
    with db.engine().begin() as conn:
        old = conn.execute(select(Application.__table__)).mappings().one()
        conn.execute(update(Application).where(Application.id == old["id"]).values(status="rejected"))
    gate = Barrier(2)

    def attempt(number):
        values = dict(old)
        values.pop("id")
        values.update(number=number, status="draft")
        gate.wait(timeout=10)
        try:
            with db.engine().begin() as conn:
                conn.execute(insert(Application).values(**values))
            return "created"
        except IntegrityError:
            return "blocked"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, ("race-1", "race-2"))) == ["blocked", "created"]
    with db.engine().connect() as conn:
        assert conn.execute(select(ApplicationActiveClient.active_count)).scalar_one() == 1
        assert len(conn.execute(select(Application.id)).all()) == 2

    if db.engine().dialect.name == "sqlite":
        values = dict(old)
        values.pop("id")
        values.update(number="race-ignore", status="draft")
        with pytest.raises(IntegrityError), db.engine().begin() as conn:
            conn.execute(insert(Application).prefix_with("OR IGNORE").values(**values))
