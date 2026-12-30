"""Offline, coherent DB + document backup/recovery. Requires operator-confirmed quiescence.

This is deliberately distinct from the existing online DB-only backups. A DB
snapshot by itself cannot synchronize filesystem uploads/deletes across workers.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from .. import __version__, migrate
from ..errors import DomainError
from . import backup

FORMAT = "creditdss-backup-v1"
_STORED = re.compile(r"[a-f0-9]{32}\.(?:pdf|jpg|png)\Z")
_REVISION = re.compile(r"[a-zA-Z0-9_]{1,128}\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_MAX_MANIFEST = 32 * 1024 * 1024
_REQUIRED = {"alembic_version", "applications", "documents", "scoring_models", "scoring_results", "decisions", "audit_log"}
_PAYLOAD = {"sqlite": "database.db", "postgresql": "database.dump"}


def _error(message: str) -> DomainError:
    # Never include DB URL, provider output, filenames or document contents.
    return DomainError(f"Комплект резервирования: {message}")


def _kind(url: str) -> str:
    try:
        parsed = make_url(url)
    except (ValueError, SQLAlchemyError):
        raise _error("некорректная конфигурация БД") from None
    if parsed.get_backend_name() not in _PAYLOAD or not parsed.database or parsed.database == ":memory:":
        raise _error("нужна файловая SQLite или отдельная база PostgreSQL")
    return parsed.get_backend_name()


@contextmanager
def _metadata_engine(url: str):
    try:
        eng = create_engine(url)
    except (ValueError, SQLAlchemyError, ImportError):
        raise _error("невозможно подключить БД") from None
    try:
        yield eng
    except (ValueError, SQLAlchemyError):
        raise _error("не удалось проверить метаданные БД") from None
    finally:
        eng.dispose()


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.resolve().as_posix()}"


def _db_metadata(url: str) -> tuple[dict, dict[str, int]]:
    with _metadata_engine(url) as eng, eng.connect() as conn:
        schema = "public" if eng.dialect.name == "postgresql" else None
        if schema and conn.execute(text("SELECT current_schema()")).scalar() != schema:
            raise _error("поддерживается стандартная схема PostgreSQL public")
        tables = set(inspect(conn).get_table_names(schema=schema))
        if not _REQUIRED <= tables:
            raise _error("в БД нет обязательных таблиц СППР")
        quote = eng.dialect.identifier_preparer.quote
        table_counts = {name: conn.execute(text(f"SELECT count(*) FROM {quote(name)}")).scalar_one()
                        for name in sorted(tables)}
        revisions = sorted(conn.execute(text("SELECT version_num FROM alembic_version")).scalars())
        if not revisions or any(not isinstance(v, str) or not _REVISION.fullmatch(v) for v in revisions):
            raise _error("неизвестная версия схемы")
        documents = {}
        for name, size in conn.execute(text("SELECT stored_name, size FROM documents")):
            if not isinstance(name, str) or not _STORED.fullmatch(name) or type(size) is not int or size < 0 or name in documents:
                raise _error("недопустимая или повторная запись документа")
            documents[name] = size
        return {"schema_revisions": revisions, "table_counts": table_counts}, documents


def _pg(tool: str, url: str, args: list[str]) -> None:
    exe = shutil.which(tool)
    if not exe:
        raise _error("нужны pg_dump и pg_restore той же основной версии, что и сервер")
    u = make_url(url)
    # Avoid leaking credentials into command-line arguments/logs; reject options
    # not represented here instead of silently connecting with different settings.
    options = {"sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT",
               "sslkey": "PGSSLKEY", "connect_timeout": "PGCONNECT_TIMEOUT"}
    if any(k not in options or not isinstance(v, str) for k, v in u.query.items()):
        raise _error("неподдерживаемые параметры подключения PostgreSQL")
    if not u.username or not u.database or not u.host or not re.fullmatch(r"[A-Za-z0-9_.-]{1,63}", u.database):
        raise _error("PostgreSQL требует явно указанные host, user и database")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env["PGPASSWORD"] = u.password or ""
    env.update({options[k]: v for k, v in u.query.items()})
    cmd = [exe, "--no-password", "-h", u.host, "-p", str(u.port or 5432), "-U", u.username,
           "-d", u.database, *args]
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, timeout=4 * 3600, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise _error(f"не удалось выполнить {tool}") from None
    if r.returncode != 0:
        raise _error(f"{tool} завершился с ошибкой; проверьте клиента, права и сервер")


def _empty_postgres(url: str) -> None:
    if _kind(url) != "postgresql":
        raise _error("для SQL-дампа нужна новая отдельная БД PostgreSQL")
    with _metadata_engine(url) as eng, eng.connect() as conn:
        # Reject any user tables/views/sequences, functions, types, or schemas;
        # a target containing a working CreditDSS installation NEVER qualifies.
        found = conn.execute(text("""
            SELECT EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspname NOT IN
                ('public','information_schema') AND n.nspname NOT LIKE 'pg_%')
            OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public')
            OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public')
            OR EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname='public')
        """)).scalar_one()
        if found:
            raise _error("целевая БД не пуста: восстановление существующей БД запрещено")


def _documents(directory: Path, expected: dict[str, int]) -> dict[str, dict]:
    if directory.is_symlink() or not directory.is_dir():
        raise _error("каталог документов отсутствует или небезопасен")
    entries = {p.name: p for p in directory.iterdir()}
    if entries.keys() != expected.keys():
        raise _error("состав файлов не соответствует таблице documents (нет файла или есть лишний)")
    result = {}
    for name, size in sorted(expected.items()):
        p = entries[name]
        if p.is_symlink() or not p.is_file():
            raise _error("документ не является обычным файлом")
        info = _digest(p)
        if info["size"] != size:
            raise _error("размер документа не соответствует БД")
        result[f"documents/{name}"] = info
    return result


def _digest(path: Path) -> dict:
    with path.open("rb") as f:
        h, size = hashlib.sha256(), 0
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            size += len(chunk)
            h.update(chunk)
        return {"size": size, "sha256": h.hexdigest()}


def _manifest_bytes(manifest: dict) -> bytes:
    return json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def _check_db_payload(path: Path, kind: str) -> None:
    if kind == "sqlite":
        backup._check_sqlite(path)
    else:
        with path.open("rb") as f:
            if f.read(5) != b"PGDMP":
                raise _error("неверный формат дампа PostgreSQL")


def make_bundle(url: str, documents_dir: Path, output: Path, *, quiesced: bool = False) -> dict:
    """Produce a new .zip only after successful full verification. Never overwrite."""
    if not quiesced:
        raise _error("остановите все API, планировщики и внешние записи, затем подтвердите --quiesced")
    kind = _kind(url)
    if kind == "sqlite" and (make_url(url).query or not Path(make_url(url).database).is_file()):
        raise _error("нужна существующая файловая SQLite без дополнительных параметров URL")
    output = Path(output)
    if output.resolve().is_relative_to(documents_dir.resolve()):
        raise _error("комплект нельзя размещать в хранилище документов")
    if output.suffix.lower() != ".zip" or output.exists() or output.is_symlink():
        raise _error("укажите новый ZIP-файл; перезапись запрещена")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".bundle-", dir=output.parent) as tmp:
            stage = Path(tmp)
            before, docs = _db_metadata(url)
            doc_info = _documents(documents_dir, docs)
            db_path = stage / _PAYLOAD[kind]
            if kind == "sqlite":
                src = Path(make_url(url).database)
                if not src.is_file():
                    raise _error("файловая SQLite не найдена")
                # Read only; unlike connect(path), cannot create a missing source DB.
                with closing(sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)) as a, closing(sqlite3.connect(db_path)) as b:
                    a.backup(b)
                if _db_metadata(_sqlite_url(db_path)) != (before, docs):
                    raise _error("снимок SQLite не совпадает с исходными метаданными")
            else:
                _pg("pg_dump", url, ["-Fc", "-f", str(db_path)])
            _check_db_payload(db_path, kind)
            files = {_PAYLOAD[kind]: _digest(db_path), **doc_info}
            manifest = {"format": FORMAT, "application_version": __version__,
                        "created_utc": datetime.now(timezone.utc).isoformat(), "database_kind": kind,
                        "consistency": "operator-confirmed-quiescence", **before, "files": files}
            raw_manifest = _manifest_bytes(manifest)
            if len(raw_manifest) > _MAX_MANIFEST:
                raise _error("слишком большой манифест")
            archive = stage / "bundle.zip"
            with archive.open("xb") as f:
                os.chmod(archive, 0o600)
                with zipfile.ZipFile(f, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
                    z.write(db_path, _PAYLOAD[kind])
                    for entry in doc_info:
                        z.write(documents_dir / entry.split("/", 1)[1], entry)
                    z.writestr("manifest.json", raw_manifest)
                f.flush()
                os.fsync(f.fileno())
            # Detect changing inventories/files. This is diagnostic, not a
            # substitute for stopping ALL writers throughout the operation.
            if _db_metadata(url) != (before, docs) or _documents(documents_dir, docs) != doc_info:
                raise _error("источник изменился при резервировании; комплект отклонён")
            verify_bundle(archive)
            # Atomic publication without replacing a pre-existing archive.
            os.link(archive, output)
            return manifest
    except (OSError, sqlite3.Error, zipfile.BadZipFile):
        raise _error("ошибка файлового ввода-вывода или ZIP; комплект не опубликован") from None


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _error("дублирующиеся поля манифеста")
        obj[key] = value
    return obj


def _load_manifest(z: zipfile.ZipFile) -> dict:
    entries = z.infolist()
    names = [e.filename for e in entries]
    if len(set(names)) != len(names) or "manifest.json" not in names:
        raise _error("неполный архив или повторяющиеся имена")
    if any(e.compress_type != zipfile.ZIP_STORED or e.flag_bits & 1 or e.is_dir()
           or stat.S_ISLNK(e.external_attr >> 16) for e in entries):
        raise _error("архив содержит недопустимые ZIP-объекты")
    if z.getinfo("manifest.json").file_size > _MAX_MANIFEST:
        raise _error("слишком большой манифест")
    try:
        m = json.loads(z.read("manifest.json"), object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError):
        raise _error("некорректный манифест") from None
    if not isinstance(m, dict) or set(m) != {"format", "application_version", "created_utc", "database_kind",
             "consistency", "schema_revisions", "table_counts", "files"} or m["format"] != FORMAT:
        raise _error("неподдерживаемый манифест")
    kind, files, counts, revisions = m["database_kind"], m["files"], m["table_counts"], m["schema_revisions"]
    if (not isinstance(kind, str) or kind not in _PAYLOAD or not isinstance(files, dict) or not isinstance(counts, dict)
            or not _REQUIRED <= counts.keys() or any(type(v) is not int or v < 0 for v in counts.values())
            or not isinstance(revisions, list) or not revisions or any(not isinstance(v, str) or not _REVISION.fullmatch(v) for v in revisions)
            or revisions != sorted(set(revisions)) or m["consistency"] != "operator-confirmed-quiescence"
            or not isinstance(m["application_version"], str) or not isinstance(m["created_utc"], str)):
        raise _error("некорректные поля манифеста")
    if set(names) != {"manifest.json", *files} or _PAYLOAD[kind] not in files or counts["documents"] != len(files) - 1:
        raise _error("архив не соответствует описи")
    for name, info in files.items():
        if (name != _PAYLOAD[kind] and not (name.startswith("documents/") and _STORED.fullmatch(name[10:]))
                or not isinstance(info, dict) or set(info) != {"size", "sha256"} or type(info["size"]) is not int
                or info["size"] < 0 or not isinstance(info["sha256"], str) or not _SHA256.fullmatch(info["sha256"])
                or z.getinfo(name).file_size != info["size"]):
            raise _error("недопустимая запись в описи")
    return m


def _verify_extract(src: Path, stage: Path | None = None) -> dict:
    try:
        with zipfile.ZipFile(src) as z:
            manifest = _load_manifest(z)
            for name, expected in manifest["files"].items():
                h = hashlib.sha256()
                size = 0
                with z.open(name) as f, (stage / name).open("xb") if stage else open(os.devnull, "wb") as dst:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        size += len(chunk)
                        if size > expected["size"]:
                            raise _error("размер файла превышен")
                        h.update(chunk)
                        dst.write(chunk)
                    if stage:
                        dst.flush()
                        os.fsync(dst.fileno())
                if {"size": size, "sha256": h.hexdigest()} != expected:
                    raise _error("контрольная сумма или размер файла не совпадают")
            return manifest
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, NotImplementedError):
        raise _error("архив повреждён или недоступен") from None


def verify_bundle(src: Path) -> dict:
    """Verify archive inventory, sizes and checksums; not provenance/signature."""
    return _verify_extract(Path(src))


def restore_bundle(src: Path, target_data_dir: Path, *, postgres_url: str | None = None, upgrade: bool = True) -> dict:
    """Restore into a nonexistent isolated directory and optional EMPTY PG database.

    Never restore into live paths or run --clean. A non-published PostgreSQL
    target after failure must be discarded (no automatic deletion of databases).
    """
    target = Path(target_data_dir)
    if target.exists() or target.is_symlink() or not target.parent.is_dir():
        raise _error("цель должна быть новым каталогом в существующем родительском каталоге")
    try:
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=target.parent) as tmp:
            stage = Path(tmp) / "data"
            stage.mkdir(mode=0o700)
            (stage / "documents").mkdir(mode=0o700)
            manifest = _verify_extract(Path(src), stage)
            kind = manifest["database_kind"]
            db_path = stage / _PAYLOAD[kind]
            _check_db_payload(db_path, kind)
            if kind == "sqlite":
                if postgres_url:
                    raise _error("для SQLite не нужна целевая база PostgreSQL")
                url = _sqlite_url(db_path)
            else:
                if not postgres_url:
                    raise _error("укажите URL новой пустой PostgreSQL в CREDITDSS_RESTORE_DATABASE_URL")
                _empty_postgres(postgres_url)
                url = postgres_url
                _pg("pg_restore", url, ["--exit-on-error", "--single-transaction", "--no-owner", "--no-acl", str(db_path)])
            original, docs = _db_metadata(url)
            if original != {k: manifest[k] for k in ("schema_revisions", "table_counts")}:
                raise _error("восстановленная БД не совпадает с манифестом")
            expected_docs = {name: info for name, info in manifest["files"].items() if name.startswith("documents/")}
            if _documents(stage / "documents", docs) != expected_docs:
                raise _error("восстановленные документы не совпадают с манифестом")
            if upgrade:
                from alembic import command
                # Explicit destination. Do not initialize source-configured directories.
                try:
                    command.upgrade(migrate.alembic_config(url), "head")
                except Exception:
                    raise _error("миграция восстановленной БД завершилась ошибкой; не переключайте сервис") from None
                current, after_docs = _db_metadata(url)
                # New tables may appear, old application/attachment/decision rows cannot disappear.
                retained = ("applications", "documents", "scoring_results", "decisions", "audit_log")
                if any(current["table_counts"][t] != original["table_counts"][t] for t in retained) or after_docs != docs:
                    raise _error("после миграции не сохранено исходное состояние")
            else:
                current = original
            if kind == "sqlite":
                _check_db_payload(db_path, kind)
                db_path.rename(stage / "creditdss.db")
            else:
                db_path.unlink()
            if target.exists() or target.is_symlink():
                raise _error("целевой каталог уже существует")
            stage.rename(target)
            return {"database_kind": kind, "source_schema_revisions": original["schema_revisions"],
                    "restored_schema_revisions": current["schema_revisions"], "table_counts": current["table_counts"],
                    "documents_verified": len(docs)}
    except (OSError, sqlite3.Error, ValueError, zipfile.BadZipFile):
        raise _error("восстановление не завершено; целевой сервис не запускать") from None
