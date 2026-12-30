"""Exercise the unpacked portable distribution with stdlib only.

Windows CI must invoke the default mode. --linux-rehearsal is deliberately
separate and cannot be mistaken for successful Windows execution. All data and
processes are created in a temporary directory owned by this smoke test.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import date, timedelta
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

CONTENT = b"%PDF-1.4\ncontrolled portable attachment fixture\n%%EOF\n"
LEGACY_LOGIN = "fixture_legacy_officer"
LEGACY_PASSWORD = "Fixture-Legacy-2026"
EXE_STEM = "КредитныйСкоринг"
MAX_EXTRACT = 2 * 1024**3


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def extract_new(archive, target, allowed_roots):
    """No extractall, no links, no traversal, no overwrite even with bad ZIP."""
    target = Path(target)
    require(not target.exists() and not target.is_symlink(), "extraction target must not exist")
    with zipfile.ZipFile(archive) as z:
        entries = z.infolist()
        require(len(entries) <= 100_000 and sum(e.file_size for e in entries) <= MAX_EXTRACT, "oversize archive")
        names = set()
        for e in entries:
            raw = e.filename.rstrip("/")
            parts = raw.split("/")
            require(raw and not any(p in ("", ".", "..") for p in parts) and not any(x in raw for x in ("\\", ":", "\x00")), "unsafe ZIP entry")
            require(PurePosixPath(raw).parts[0] in allowed_roots, "unexpected archive root")
            require(raw.casefold() not in names and not (e.flag_bits & 1), "duplicate or encrypted ZIP entry")
            mode = e.external_attr >> 16
            require(not stat.S_ISLNK(mode) and stat.S_IFMT(mode) in (0, stat.S_IFREG, stat.S_IFDIR), "non-regular ZIP entry")
            names.add(raw.casefold())
        target.mkdir()
        for e in entries:
            dst = target.joinpath(*PurePosixPath(e.filename).parts)
            if e.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            with z.open(e) as src, dst.open("xb") as out:
                shutil.copyfileobj(src, out, length=1024**2)
            if sys.platform != "win32":
                os.chmod(dst, 0o700 if e.external_attr >> 16 & 0o111 else 0o600)


def unpack(archive, root, linux):
    extract_new(archive, root, {"CreditDSS"})
    bundle = root / "CreditDSS"
    exe = bundle / (EXE_STEM if linux else f"{EXE_STEM}.exe")
    require(exe.is_file(), "portable executable missing")
    require(not (bundle / "data").exists(), "packaged data directory is forbidden")
    require((bundle / "README.txt").is_file() and (bundle / "LICENSE.txt").is_file(), "portable documents missing")
    require(not any(f.name.casefold() in {".env", "creditdss.db", "secret.key"} for f in bundle.rglob("*")), "runtime data packaged")
    return bundle, exe


def child_environment(cwd, port):
    """Frozen app must not rely on builder's Python, Node, venv or real config."""
    cwd = Path(cwd)
    private = cwd / "Изолированный профиль"
    private.mkdir(exist_ok=True)
    tmp = private / "temp"
    tmp.mkdir(exist_ok=True)
    env = {}
    if sys.platform == "win32":
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS"):
            if k in os.environ:
                env[k] = os.environ[k]
        windows = Path(os.environ["SYSTEMROOT"])
        env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows, windows / "System32/Wbem")))
        env.update(USERPROFILE=str(private), APPDATA=str(private), LOCALAPPDATA=str(private))
    else:
        env.update(PATH="/usr/bin:/bin", HOME=str(private), LANG="C.UTF-8")
    env.update(TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp), PYTHONIOENCODING="utf-8",
               CREDITDSS_HOST="127.0.0.1", CREDITDSS_PORT=str(port), CREDITDSS_NO_BROWSER="true",
               CREDITDSS_SCHEDULER_ENABLED="false", CREDITDSS_ENVIRONMENT="development")
    return env


@contextmanager
def occupied_port():
    sock = socket.socket()
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 0))
        # The launcher searches at most 100 ports starting at this one.
        require(sock.getsockname()[1] < 65535, "reserved ephemeral port has no successor; retry on a new runner")
        sock.listen(1)
        yield sock.getsockname()[1]
        require(sock.fileno() >= 0, "reserved port unexpectedly released")
    finally:
        sock.close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def request(url, path, *, method="GET", token=None, body=None, form=None, raw=None, content_type=None, status=200, headers=None):
    require(url.startswith("http://127.0.0.1:") and path.startswith("/") and not path.startswith("//"), "only test-local HTTP")
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    payload = raw
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h["Content-Type"] = "application/json"
    if form is not None:
        payload = urllib.parse.urlencode(form).encode("ascii")
        h["Content-Type"] = "application/x-www-form-urlencoded"
    if content_type:
        h["Content-Type"] = content_type
    try:
        with HTTP.open(urllib.request.Request(url + path, data=payload, headers=h, method=method), timeout=30) as resp:
            code, data = resp.status, resp.read(32 * 1024**2 + 1)
    except urllib.error.HTTPError as e:
        code, data = e.code, e.read(4096)
    require(code == status, f"{method} {path.split('?')[0]} returned HTTP {code}, expected {status}")
    require(len(data) <= 32 * 1024**2, "unexpectedly large smoke response")
    return data


def json_request(*args, **kwargs):
    return json.loads(request(*args, **kwargs))


def login(url, username, password):
    obj = json_request(url, "/api/auth/token", method="POST", form={"username": username, "password": password})
    require(isinstance(obj.get("access_token"), str) and obj["access_token"], "missing login token")
    return obj["access_token"]


def stop_process(process):
    if process.poll() is not None:
        return "already_exited"
    try:
        process.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGINT)
        process.wait(timeout=12)
        return "signal"
    except (OSError, subprocess.TimeoutExpired):
        process.terminate()
        try:
            process.wait(timeout=8)
            return "terminate_owned_process"
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=8)
            return "kill_owned_process"


@contextmanager
def running(exe, cwd, base_port, version, summary, label):
    env = child_environment(cwd, base_port)
    log = cwd / f"{label}.log"
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    with log.open("wb") as stream:
        process = subprocess.Popen([str(exe)], cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.STDOUT,
                                   creationflags=flags)
        try:
            process.stdin.write(b"n\n")  # actual initial launcher prompt, no large demo population
            process.stdin.flush()
            process.stdin.close()
            deadline = time.monotonic() + 120
            match = None
            while time.monotonic() < deadline:
                require(process.poll() is None, f"portable launcher exited before readiness (code={process.returncode})")
                data = log.read_bytes().decode("utf-8", errors="replace")
                # Banner only emitted after launcher HTTP health probe succeeded.
                match = re.search(r"СППР «Кредитный скоринг» работает: (http://127\.0\.0\.1:(\d+))/", data)
                if match:
                    break
                time.sleep(.2)
            require(match is not None, "no process readiness banner within 120s")
            url, port = match.group(1), int(match.group(2))
            require(base_port < port <= min(base_port + 99, 65535), "occupied port was not skipped correctly")
            health = json_request(url, "/api/health")
            require(health.get("status") == "ok" and health.get("version") == version and not health.get("mode"), "unexpected health contract")
            require(not (cwd / "data").exists() and (exe.parent / "data/creditdss.db").is_file(), "data must live next to frozen exe, not cwd")
            summary["launches"].append({"stage": label, "ready": True, "occupied_port_skipped": True})
            yield url
        except BaseException:
            # This log belongs to the disposable fixture, not operational data.
            # Keep diagnostics terse; never echo token/credential-bearing API bodies.
            lines = log.read_bytes().decode("utf-8", errors="replace").splitlines()
            safe = [x for x in lines[-30:] if not any(w in x.casefold() for w in ("password", "пароль", "access_token", "authorization"))]
            print("Launcher diagnostic tail (fixture only):\n" + "\n".join(safe), file=sys.stderr)
            raise
        finally:
            mode = stop_process(process)
            summary.setdefault("stops", []).append({"stage": label, "mode": mode})


def cli(exe, cwd, base_port, args):
    result = subprocess.run([str(exe), *args], env=child_environment(cwd, base_port), cwd=cwd,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    require(result.returncode == 0, f"portable CLI {args[0]} failed (exit {result.returncode})")
    return result.stdout.decode("utf-8", errors="replace")


def check_static(url):
    html = request(url, "/").decode("utf-8")
    require('id="root"' in html and "Кредитный скоринг" in html, "built SPA index missing")
    assets = re.findall(r'(?:src|href)="(/assets/[^"\s]+\.(?:js|css))"', html)
    require(any(a.endswith(".js") for a in assets) and any(a.endswith(".css") for a in assets), "built SPA asset tags missing")
    for asset in assets:
        require(len(request(url, asset)) > 100, "built SPA asset missing")


def new_user(url, admin_token, role):
    username = f"smoke_{role}"
    password = secrets.token_urlsafe(24)
    obj = json_request(url, "/api/admin/users", method="POST", token=admin_token,
        body={"login": username, "full_name": "Контрольная фикстура", "role": role, "password": password,
              "active": True, "limit_amount": None})
    require(obj.get("role") == role, "created user has unexpected role")
    return username, password, login(url, username, password)


def body():
    today = date.today()
    return {"client": {"last_name": "КонтрольнаяФикстура", "first_name": "Тест", "middle_name": "", "birth_date": "1985-01-01",
                       "passport_series": "0000", "passport_number": "000002", "passport_issued": "2010-01-01",
                       "citizenship": "РФ", "reg_address": "Тестовая фикстура", "phone": "+70000000000", "email": ""},
            "employment": {"employment_type": "employee", "employer": "Fixture", "position": "Fixture", "experience_months": 60,
                           "income_confirmed": 120000},
            "application": {"product_id": 1, "amount": 125000, "term_months": 24, "purpose": "Smoke fixture", "channel": "office",
                            "marital_status": "single", "dependents": 0, "education": "higher", "housing": "own"},
            "consents": [{"kind": k, "signed_at": today.isoformat(), "valid_until": (today + timedelta(days=30)).isoformat()}
                         for k in ("pd", "bki")]}


def upload(url, token, app_id):
    boundary = "SmokeBoundary" + secrets.token_hex(8)
    raw = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"kind\"\r\n\r\nSmoke fixture\r\n"
           f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"fixture.pdf\"\r\n"
           "Content-Type: application/pdf\r\n\r\n").encode("ascii") + CONTENT + f"\r\n--{boundary}--\r\n".encode("ascii")
    obj = json_request(url, f"/api/applications/{app_id}/documents", method="POST", token=token,
                       raw=raw, content_type=f"multipart/form-data; boundary={boundary}")
    require(len(obj["documents"]) == 1, "attachment not stored")
    return obj["documents"][0]["id"]


def check_document(url, token, app_id, doc_id, expected_hash):
    data = request(url, f"/api/applications/{app_id}/documents/{doc_id}", token=token)
    require(hashlib.sha256(data).hexdigest() == expected_hash, "downloaded attachment changed")


def check_reports(url, head_token):
    day = date.today().isoformat()
    params = f"?date_from={day}&date_to={day}"
    workbook = request(url, "/api/reports/applications" + params + "&format=xlsx", token=head_token)
    with zipfile.ZipFile(io.BytesIO(workbook)) as z:
        require("xl/workbook.xml" in z.namelist() and z.testzip() is None, "invalid generated XLSX")
    pdf = request(url, "/api/reports/applications" + params + "&format=pdf", token=head_token)
    require(pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-1024:], "invalid generated PDF")


def read_schema(db_path):
    require(db_path.is_file(), "fixture database missing")
    # never create/modify any data during verification
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity check failed")
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def assert_card(url, token, app_id, number, revision_id, score_id):
    obj = json_request(url, f"/api/applications/{app_id}", token=token)
    require(obj["number"] == number and obj["revision_id"] == revision_id and obj["scoring"]["id"] == score_id,
            "saved application, revision or scoring not preserved")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--legacy-fixture", type=Path, required=True)
    p.add_argument("--result", type=Path, required=True, help="new non-sensitive smoke JSON receipt")
    p.add_argument("--linux-rehearsal", action="store_true")
    args = p.parse_args()
    require((args.linux_rehearsal and sys.platform == "linux") or (not args.linux_rehearsal and sys.platform == "win32"),
            "Windows smoke must run on Windows; Linux rehearsal explicitly separate")
    archive, fixture = args.archive.resolve(), args.legacy_fixture.resolve()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    platform_expected = "linux_rehearsal" if args.linux_rehearsal else "windows_x64"
    require(manifest["platform"] == platform_expected and manifest["archive_sha256"] == sha256(archive)
            and manifest["archive_size_bytes"] == archive.stat().st_size, "build receipt mismatch")
    version = manifest["application_version"]
    result_file = args.result.resolve()
    require(not result_file.exists() and result_file.parent.is_dir(), "new result destination required")
    report = {"platform": platform_expected, "source_commit": manifest["source_commit"], "archive_sha256": manifest["archive_sha256"],
              "fixture_only": True, "status": "incomplete", "launches": [], "checks": {}}
    old_hash = sha256(fixture)
    try:
        with tempfile.TemporaryDirectory(prefix="CDSS проба ") as temp:
            root = Path(temp)
            fresh, exe = unpack(archive, root / "Чистая установка", args.linux_rehearsal)
            cwd = root / "Другой каталог"
            cwd.mkdir()
            with occupied_port() as occupied:
                with running(exe, cwd, occupied, version, report, "first-start") as url:
                    check_static(url)
                    request(url, "/api/applications", status=401)
                    admin = login(url, "admin", "admin")
                    officer_name, officer_pass, officer = new_user(url, admin, "credit_officer")
                    _, _, head = new_user(url, admin, "head")
                    app = json_request(url, "/api/applications", method="POST", token=officer, body=body(),
                                       headers={"Idempotency-Key": "portable-smoke-fixture-001"})
                    require(app["status"] == "draft" and app["revision_id"], "draft creation failed")
                    app_id, number = app["id"], app["number"]
                    doc_id = upload(url, officer, app_id)
                    registered = json_request(url, f"/api/applications/{app_id}/register?expected_revision_id={app['revision_id']}", method="POST", token=officer)
                    require(registered["scoring"] is not None and registered["revision_status"] == "registered", "portable scoring failed")
                    revision_id, score_id = registered["revision_id"], registered["scoring"]["id"]
                    digest = hashlib.sha256(CONTENT).hexdigest()
                    check_document(url, officer, app_id, doc_id, digest)
                    check_reports(url, head)
                    report["checks"].update(first_launch=True, static_assets=True, login=True, fixture_application=True,
                                            actual_scoring=True, attachment_roundtrip=True, pdf_xlsx=True)
                with running(exe, cwd, occupied, version, report, "restart") as url:
                    check_static(url)
                    officer = login(url, officer_name, officer_pass)
                    assert_card(url, officer, app_id, number, revision_id, score_id)
                    check_document(url, officer, app_id, doc_id, digest)
                    report["checks"]["restart_persistence"] = True
                backup = root / "Проверяемая копия.zip"
                cli(exe, cwd, occupied, ["backup-bundle", "--quiesced", "--output", str(backup)])
                cli(exe, cwd, occupied, ["verify-bundle", str(backup)])
                restored, restored_exe = unpack(archive, root / "Восстановление", args.linux_rehearsal)
                cli(exe, cwd, occupied, ["restore-bundle", str(backup), "--target-data-dir", str(restored / "data"), "--isolated"])
                with running(restored_exe, cwd, occupied, version, report, "isolated-restore") as url:
                    officer = login(url, officer_name, officer_pass)
                    assert_card(url, officer, app_id, number, revision_id, score_id)
                    check_document(url, officer, app_id, doc_id, digest)
                    report["checks"]["bundle_restore"] = True
                # Genuine old migration schema with old rows, separate from fresh copy.
                staged = root / "Старая фикстура"
                extract_new(fixture, staged, {"data", "metadata.json"})
                m = json.loads((staged / "metadata.json").read_text(encoding="utf-8"))
                require(m["fixture_only"] is True and read_schema(staged / "data/creditdss.db") == m["source_schema"], "legacy fixture schema mismatch")
                require(sha256(staged / "data/creditdss.db") == m["db_sha256"] and sha256(staged / "data/documents" / m["stored_name"]) == m["document_sha256"], "legacy fixture bytes mismatch")
                upgrade, upgraded_exe = unpack(archive, root / "Обновление старой базы", args.linux_rehearsal)
                shutil.copytree(staged / "data", upgrade / "data")
                with running(upgraded_exe, cwd, occupied, version, report, "legacy-upgrade") as url:
                    token = login(url, LEGACY_LOGIN, LEGACY_PASSWORD)
                    obj = json_request(url, f"/api/applications/{m['application_id']}", token=token)
                    require(obj["number"] == m["number"] and obj["status"] == m["status"] and obj["revision_status"] == "legacy_unknown", "legacy application history rewritten")
                    require(obj["scoring"]["id"] == m["score_id"] and obj["decisions"][-1]["id"] == m["decision_id"], "legacy scoring or decision lost")
                    check_document(url, token, m["application_id"], m["document_id"], m["document_sha256"])
                require(read_schema(upgrade / "data/creditdss.db") == m["expected_head"], "frozen migration did not reach expected head")
                with closing(sqlite3.connect((upgrade / "data/creditdss.db").resolve().as_uri() + "?mode=ro", uri=True)) as s:
                    require(s.execute("SELECT amount FROM applications WHERE id=?", (m["application_id"],)).fetchone()[0] == m["amount"], "legacy amount changed")
                    require(s.execute("SELECT action FROM audit_log WHERE id=?", (m["audit_id"],)).fetchone()[0] == "Проверка старого аудита", "legacy audit lost")
                verified = json.loads(cli(upgraded_exe, cwd, occupied, ["verify-audit"]).strip().splitlines()[-1])
                require(verified["valid"] and verified["legacy_count"] == 1 and not verified["legacy_verified"], "legacy audit chain not preserved honestly")
                # Rollback rehearsal means recover the untouched pre-upgrade fixture,
                # not destructively downgrade the migrated production schema.
                rollback = root / "Репетиция возврата"
                extract_new(fixture, rollback, {"data", "metadata.json"})
                require(sha256(fixture) == old_hash and read_schema(rollback / "data/creditdss.db") == m["source_schema"]
                        and sha256(rollback / "data/creditdss.db") == m["db_sha256"], "pre-upgrade snapshot changed")
                report["checks"].update(legacy_migration=True, legacy_history_document_audit=True, pre_upgrade_snapshot_untouched=True)
        report["status"] = "passed"
    except BaseException:
        report["status"] = "failed"
        raise
    finally:
        with result_file.open("x", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))


if __name__ == "__main__":
    main()
