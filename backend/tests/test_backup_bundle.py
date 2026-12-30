"""Offline recovery of actual API-created fixtures; no applicant data or live DB."""
import hashlib
import json
import uuid
import zipfile

import pytest
from sqlalchemy import create_engine, text
from alembic.script import ScriptDirectory

from creditdss import audit_chain, db, migrate
from creditdss.config import get_settings
from creditdss.errors import DomainError
from creditdss.services import backup_bundle as bundle
from conftest import PG, _pg_exec, _pg_url
from factories import application_body, register_current

CONTENT = b"%PDF-1.4\ncontrolled attachment fixture\n%%EOF\n"


@pytest.fixture
def attachment(client, login, session, monkeypatch):
    from creditdss.services import integration
    from test_applications import CLEAN_BKI
    monkeypatch.setattr(integration, "demo_bki", lambda subject: dict(CLEAN_BKI, raw={"test": True}))
    monkeypatch.setattr(integration, "demo_abs", lambda subject: integration._normalize_abs(
        {"is_client": True, "client_since_months": 30, "salary_project": True, "salary_avg": 120000}))
    r = client.post("/api/applications", json=application_body(), headers=login("officer"))
    assert r.status_code == 200, r.text
    app = r.json()
    r = client.post(f"/api/applications/{app['id']}/documents", headers=login("officer"),
                    data={"kind": "fixture"}, files={"file": ("fixture.pdf", CONTENT, "application/pdf")})
    assert r.status_code == 200, r.text
    r = register_current(client, app['id'], headers=login("officer"))
    assert r.status_code == 200 and r.json()["status"] == "review", r.text
    sc = r.json()["scoring"]
    r = client.post(f"/api/applications/{app['id']}/decision", headers=login("underwriter"),
                    json={"reviewed_scoring_id": sc["id"], "outcome": "approve", "amount": sc["rec_amount"], "term_months": sc["rec_term"], "rate": sc["rec_rate"]})
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    row = session.execute(text("SELECT id, stored_name, size FROM documents")).one()
    return app, row


@pytest.fixture
def pg_target():
    if not PG:
        yield None
        return
    name = f"cd_bundle_{uuid.uuid4().hex[:10]}"
    _pg_exec(f"CREATE DATABASE {name}")
    yield _pg_url(name)
    _pg_exec(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _archive(db_url, tmp_path):
    path = tmp_path / "bundle.zip"
    manifest = bundle.make_bundle(db_url, get_settings().documents_dir, path, quiesced=True)
    return path, manifest


def test_backup_bundle_actual_restore(attachment, db_url, tmp_path, pg_target, monkeypatch):
    app, row = attachment
    path, m = _archive(db_url, tmp_path)
    assert bundle.verify_bundle(path) == m
    assert m["schema_revisions"] == sorted(ScriptDirectory.from_config(migrate.alembic_config(db_url)).get_heads())
    assert m["table_counts"]["applications"] == m["table_counts"]["documents"] == m["table_counts"]["scoring_results"] == m["table_counts"]["decisions"] == 1
    assert m["files"][f"documents/{row.stored_name}"] == {
        "size": len(CONTENT), "sha256": hashlib.sha256(CONTENT).hexdigest()}
    with zipfile.ZipFile(path) as z:
        assert set(z.namelist()) == {"manifest.json", bundle._PAYLOAD[m["database_kind"]], f"documents/{row.stored_name}"}
        assert b"postgresql://" not in z.read("manifest.json")
        assert b"fixture.pdf" not in z.read("manifest.json")
    target = tmp_path / "new_data"
    result = bundle.restore_bundle(path, target, postgres_url=pg_target)
    assert result["documents_verified"] == 1 and result["table_counts"] == m["table_counts"]
    assert (target / "documents" / row.stored_name).read_bytes() == CONTENT
    url = pg_target or f"sqlite:///{target / 'creditdss.db'}"
    eng = create_engine(url)
    try:
        with eng.connect() as conn, db.engine().connect() as original:
            assert conn.execute(text("SELECT number, status FROM applications")).one() == original.execute(text("SELECT number, status FROM applications")).one()
            for table in ("documents", "scoring_results", "decisions", "scoring_models"):
                assert conn.execute(text(f"SELECT * FROM {table} ORDER BY id")).all() == original.execute(text(f"SELECT * FROM {table} ORDER BY id")).all()
            after = audit_chain.verify(conn)
            before = audit_chain.verify(original)
            assert after == before and after["valid"] and after["chained_count"] >= 2
    finally:
        eng.dispose()
    # Exercise the user-facing download in a newly configured isolated app.
    from fastapi.testclient import TestClient
    from creditdss.main import create_app
    try:
        with monkeypatch.context() as restored:
            restored.setenv("CREDITDSS_DATA_DIR", str(target))
            restored.setenv("CREDITDSS_DATABASE_URL", url)
            get_settings.cache_clear()
            db.configure(url)
            with TestClient(create_app()) as api:
                token = api.post("/api/auth/token", data={"username": "officer", "password": "secret1"})
                assert token.status_code == 200
                h = {"Authorization": f"Bearer {token.json()['access_token']}"}
                card = api.get(f"/api/applications/{app['id']}", headers=h)
                assert card.status_code == 200 and card.json()["status"] == "approved"
                dl = api.get(f"/api/applications/{app['id']}/documents/{row.id}", headers=h)
                assert dl.status_code == 200 and dl.content == CONTENT
    finally:
        get_settings.cache_clear()
        db.configure(db_url)
    # Original file and DB remain untouched.
    assert (get_settings().documents_dir / row.stored_name).read_bytes() == CONTENT
    with pytest.raises(DomainError, match="новым каталогом"):
        bundle.restore_bundle(path, target, postgres_url=pg_target)
    if PG:
        with pytest.raises(DomainError, match="целевая БД не пуста"):
            bundle.restore_bundle(path, tmp_path / "other", postgres_url=db_url)
        assert not (tmp_path / "other").exists()


def test_refuses_unconfirmed_missing_mismatched_and_orphan_files(attachment, db_url, tmp_path):
    _, row = attachment
    documents = get_settings().documents_dir
    output = tmp_path / "bundle.zip"
    with pytest.raises(DomainError, match="quiesced"):
        bundle.make_bundle(db_url, documents, output)
    src = documents / row.stored_name
    src.unlink()
    with pytest.raises(DomainError, match="состав файлов"):
        bundle.make_bundle(db_url, documents, output, quiesced=True)
    src.write_bytes(CONTENT + b"!")
    with pytest.raises(DomainError, match="размер документа"):
        bundle.make_bundle(db_url, documents, output, quiesced=True)
    src.write_bytes(CONTENT)
    extra = documents / ("a" * 32 + ".pdf")
    extra.write_bytes(CONTENT)
    with pytest.raises(DomainError, match="состав файлов"):
        bundle.make_bundle(db_url, documents, output, quiesced=True)
    extra.unlink()
    path, _ = _archive(db_url, tmp_path)
    previous = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(DomainError, match="перезапись запрещена"):
        bundle.make_bundle(db_url, documents, path, quiesced=True)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == previous


def test_tampered_archives_never_publish_destination(attachment, db_url, tmp_path, pg_target):
    _, row = attachment
    path, _ = _archive(db_url, tmp_path)
    with zipfile.ZipFile(path) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    doc = f"documents/{row.stored_name}"
    bad_manifest = json.loads(entries["manifest.json"])
    bad_manifest["files"]["../escape.pdf"] = bad_manifest["files"].pop(doc)
    cases = [
        {k: (b"X" + v[1:] if k == doc else v) for k, v in entries.items()},
        {k: v for k, v in entries.items() if k != doc},
        {**{k: v for k, v in entries.items() if k not in (doc, "manifest.json")},
         "../escape.pdf": CONTENT, "manifest.json": json.dumps(bad_manifest).encode()},
    ]
    for i, contents in enumerate(cases):
        bad = tmp_path / f"bad-{i}.zip"
        target = tmp_path / f"target-{i}"
        with zipfile.ZipFile(bad, "w", compression=zipfile.ZIP_STORED) as z:
            for k, v in contents.items():
                z.writestr(k, v)
        with pytest.raises(DomainError):
            bundle.verify_bundle(bad)
        with pytest.raises(DomainError):
            bundle.restore_bundle(bad, target, postgres_url=pg_target)
        assert not target.exists()
        assert not (tmp_path / "escape.pdf").exists()
    if PG:
        bundle._empty_postgres(pg_target)


def test_older_bundle_upgrade_retains_legacy_audit(tmp_path, monkeypatch, pg_target):
    from alembic import command
    monkeypatch.setenv("CREDITDSS_DATA_DIR", str(tmp_path / "source_data"))
    get_settings.cache_clear()
    legacy_pg_name = f"cd_bundle_old_{uuid.uuid4().hex[:10]}" if PG else None
    if legacy_pg_name:
        _pg_exec(f"CREATE DATABASE {legacy_pg_name}")
    try:
        docs = get_settings().documents_dir
        docs.mkdir(parents=True)
        source = tmp_path / "legacy.db"
        url = _pg_url(legacy_pg_name) if legacy_pg_name else f"sqlite:///{source}"
        command.upgrade(migrate.alembic_config(url), "0005")
        eng = create_engine(url)
        with eng.begin() as conn:
            conn.execute(text("INSERT INTO audit_log (id,created_at,user_login,action,entity,entity_id,changes) "
                              "VALUES (50,CURRENT_TIMESTAMP,'fixture','legacy','','','{}')"))
            row = conn.execute(text("SELECT * FROM audit_log")).one()
        eng.dispose()
        path = tmp_path / "legacy.zip"
        m = bundle.make_bundle(url, docs, path, quiesced=True)
        assert m["schema_revisions"] == ["0005"]
        target = tmp_path / "restored"
        result = bundle.restore_bundle(path, target, postgres_url=pg_target)
        assert result["restored_schema_revisions"] == sorted(ScriptDirectory.from_config(migrate.alembic_config(url)).get_heads())
        eng = create_engine(pg_target or f"sqlite:///{target / 'creditdss.db'}")
        try:
            with eng.connect() as conn:
                assert conn.execute(text("SELECT * FROM audit_log")).one() == row
                check = audit_chain.verify(conn)
                assert check["valid"] and check["legacy_count"] == 1
        finally:
            eng.dispose()
    finally:
        get_settings.cache_clear()
        if legacy_pg_name:
            _pg_exec(f"DROP DATABASE IF EXISTS {legacy_pg_name} WITH (FORCE)")


def test_cli_roundtrip_and_explicit_gates(attachment, db_url, tmp_path, pg_target, monkeypatch, capsys):
    from creditdss.cli import main
    monkeypatch.setenv("CREDITDSS_DATABASE_URL", db_url)
    get_settings.cache_clear()
    output = tmp_path / "manual.zip"
    with pytest.raises(SystemExit, match="quiesced"):
        main(["backup-bundle", "--output", str(output)])
    main(["backup-bundle", "--quiesced", "--output", str(output)])
    main(["verify-bundle", str(output)])
    assert output.is_file() and "SHA-256 проверены" in capsys.readouterr().out
    # CLI refuses restoration inside the configured source data directory.
    with pytest.raises(SystemExit, match="вне текущей"):
        main(["restore-bundle", str(output), "--target-data-dir", str(tmp_path / "inside"), "--isolated"])
    target = tmp_path.parent / f"cli_restored_{uuid.uuid4().hex[:8]}"
    args = ["restore-bundle", str(output), "--target-data-dir", str(target)]
    if pg_target:
        monkeypatch.setenv("CREDITDSS_RESTORE_DATABASE_URL", pg_target)
        args.append("--postgresql")
    with pytest.raises(SystemExit, match="isolated"):
        main(args)
    main([*args, "--isolated"])
    assert target.is_dir() and (target / "documents" / attachment[1].stored_name).read_bytes() == CONTENT
    assert "рабочая БД не переключена" in capsys.readouterr().out
