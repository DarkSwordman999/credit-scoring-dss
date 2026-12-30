"""Integrity checks on temporary DBs; no actual applicant data."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from creditdss import audit, audit_chain, db, migrate
from creditdss.models import AuditLog


def test_api_append_and_rollback(client, login, session):
    login("officer")
    with db.engine().connect() as conn:
        verified = audit_chain.verify(conn)
        assert verified["valid"] and verified["chained_count"] >= 1
        assert not verified["legacy_verified"]
    with db.session("immediate") as s:
        audit.log(s, None, "rollback fixture")
        s.flush()
        s.rollback()
    with db.engine().connect() as conn:
        assert audit_chain.verify(conn) == verified


def test_concurrent_append_and_multiple_events(session):
    def write(i):
        with db.session("immediate") as s:
            audit.log(s, None, "test A", "fixture", i, {"hello": ["\u0430", "b"]})
            audit.log(s, None, "test B", "fixture", i)
            s.commit()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(16)))
    with db.engine().connect() as conn:
        result = audit_chain.verify(conn)
        assert result["valid"] and result["chained_count"] == 32


def test_untracked_sql_append_is_detected(session):
    with db.engine().begin() as conn:
        conn.execute(text("INSERT INTO audit_log (created_at,user_login,action,entity,entity_id,changes) "
                          "VALUES (CURRENT_TIMESTAMP,'fixture','direct SQL','','','{}')"))
    with db.engine().connect() as conn:
        assert not audit_chain.verify(conn)["valid"]


def test_tampering_with_hash_chain_is_blocked(session):
    with db.session("immediate") as s:
        audit.log(s, None, "fixture")
        s.commit()
    for stmt in ("UPDATE audit_chain_entries SET record_hash='bad'", "DELETE FROM audit_chain_entries"):
        with pytest.raises(DBAPIError):
            with db.engine().begin() as conn:
                conn.execute(text(stmt))


def test_changed_audit_event_detected_after_trigger_is_bypassed(session):
    with db.session("immediate") as s:
        audit.log(s, None, "fixture")
        s.commit()
    # Privileged tampering deliberately simulated against fixture only.
    with db.engine().begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("DROP TRIGGER audit_log_no_update ON audit_log"))
        else:
            conn.execute(text("DROP TRIGGER audit_log_no_update"))
        conn.execute(text("UPDATE audit_log SET action='changed'"))
    with db.engine().connect() as conn:
        assert not audit_chain.verify(conn)["valid"]


def test_migration_preserves_legacy_rows(tmp_path):
    from alembic import command
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    command.upgrade(migrate.alembic_config(url), "0005")
    eng = db.make_engine(url)
    try:
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO audit_log (id,created_at,user_login,action,entity,entity_id,changes) "
                              "VALUES (50,CURRENT_TIMESTAMP,'fixture','legacy','','','{}')"))
            original = conn.execute(text("SELECT * FROM audit_log")).all()
        migrate.upgrade(url)
        with eng.connect() as conn:
            assert conn.execute(text("SELECT * FROM audit_log")).all() == original
            result = audit_chain.verify(conn)
            assert result["valid"] and result["legacy_count"] == 1
            assert result["legacy_verified"] is False
        from sqlalchemy.orm import Session
        with Session(eng) as s:
            audit.log(s, None, "new fixture")
            s.commit()
        with eng.connect() as conn:
            result = audit_chain.verify(conn)
            assert result["valid"] and result["chained_count"] == 1
    finally:
        eng.dispose()


def test_external_anchor_accepts_appends_and_detects_wrong_prefix(session):
    with db.session("immediate") as s:
        audit.log(s, None, "first")
        s.commit()
    with db.engine().connect() as conn:
        anchor = audit_chain.verify(conn)
    with db.session("immediate") as s:
        audit.log(s, None, "second")
        s.commit()
    with db.engine().connect() as conn:
        assert audit_chain.verify(conn, anchor_count=anchor["chained_count"], anchor_sha256=anchor["head_sha256"])["valid"]
        assert not audit_chain.verify(conn, anchor_count=anchor["chained_count"], anchor_sha256="0"*64)["valid"]
