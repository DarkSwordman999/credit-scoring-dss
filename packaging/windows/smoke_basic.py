"""Independent Basic edition HTTP/migration smoke on a copied source directory."""
from contextlib import closing, contextmanager
import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from smoke_portable import require, stop_process
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parents[2]
URL = "http://127.0.0.1:5000"


class LocalRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(urllib.parse.urlsplit(newurl).netloc == "127.0.0.1:5000", "redirect left Basic test address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), LocalRedirect())


def call(client, path, form=None):
    data = urllib.parse.urlencode(form).encode("ascii") if form is not None else None
    with client.open(URL + path, data=data, timeout=10) as r:
        require(r.status == 200 and urllib.parse.urlsplit(r.geturl()).netloc == "127.0.0.1:5000", "Basic HTTP request failed")
        return r.read(4 * 1024**2).decode("utf-8"), urllib.parse.urlsplit(r.geturl()).path


def seed_old(app, password):
    db_path = app / "creditdss.db"
    require(not db_path.exists(), "Basic fixture must be new")
    schema = (app / "schema.sql").read_text(encoding="utf-8")
    schema = "\n".join(line for line in schema.splitlines() if "recommendation_reason" not in line)
    with closing(sqlite3.connect(db_path)) as c:
        c.executescript(schema)
        c.execute("INSERT INTO users(id,login,password_hash) VALUES (1,'fixture_basic',?)", (generate_password_hash(password),))
        c.execute("INSERT INTO products(id,name,min_amount,max_amount,min_term,max_term,rate) VALUES (1,'Fixture',10000,500000,3,36,15)")
        c.execute("INSERT INTO clients(id,last_name,first_name,birth_date,passport) VALUES (1,'СтараяФикстура','Тест','1980-01-01','0000 000001')")
        c.execute("INSERT INTO applications(id,client_id,product_id,created_at,amount,term,income,experience,pdn,recommendation,status) VALUES (1,1,1,'2026-01-01',50000,12,120000,60,.2,'reject','rejected')")
        c.commit()
    return db_path


@contextmanager
def running(app, env, log):
    # Basic's documented app.py entry point has a fixed loopback port. Fail
    # without disturbing another process if the dedicated test port is taken.
    # Verify there is no listener; a TCP connection in TIME_WAIT is not a
    # running service and must not incorrectly prevent the restart check.
    with socket.socket() as check:
        check.settimeout(.2)
        require(check.connect_ex(("127.0.0.1", 5000)) != 0,
                "Basic port 5000 already occupied; use a clean runner")
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    with log.open("wb") as stream:
        proc = subprocess.Popen([sys.executable, "app.py"], cwd=app, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                creationflags=flags)
        try:
            deadline = time.monotonic() + 45
            ready = False
            while time.monotonic() < deadline:
                require(proc.poll() is None, "Basic server exited before readiness")
                try:
                    _, path = call(opener(), "/login")
                    if path == "/login":
                        ready = True
                        break
                except (OSError, urllib.error.URLError):
                    pass
                time.sleep(.2)
            require(ready, "Basic server failed readiness")
            yield
        finally:
            stop_process(proc)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--result", type=Path, required=True)
    p.add_argument("--linux-rehearsal", action="store_true")
    args = p.parse_args()
    require((args.linux_rehearsal and sys.platform == "linux") or (not args.linux_rehearsal and sys.platform == "win32"), "wrong platform for Basic smoke")
    output = args.result.resolve()
    require(not output.exists() and output.parent.is_dir(), "new result required")
    result = {"platform": "linux_rehearsal" if args.linux_rehearsal else "windows_basic", "fixture_only": True,
              "status": "incomplete", "checks": {}}
    try:
        with tempfile.TemporaryDirectory(prefix="Basic пробная папка ") as temp:
            root = Path(temp)
            app = root / "Базовая редакция"
            shutil.copytree(ROOT / "editions/basic/app", app,
                ignore=shutil.ignore_patterns(".venv", "creditdss.db", "secret.key", "__pycache__", ".pytest_cache", "wheels"))
            env = dict(os.environ, SECRET_KEY=secrets.token_urlsafe(32), PYTHONIOENCODING="utf-8", FLASK_DEBUG="0")
            env.pop("PYTHONPATH", None)
            subprocess.run([sys.executable, "-m", "pytest", "-q", "test_guard.py", "test_terms_invariants.py"], cwd=app, env=env, timeout=100, check=True)
            result["checks"]["basic_unit_tests"] = True
            password = secrets.token_urlsafe(24)
            db_path = seed_old(app, password)
            with running(app, env, root / "basic-first.log"):
                client = opener()
                _, path = call(client, "/login", {"login": "fixture_basic", "password": password})
                require(path == "/", "Basic login failed")
                form = {"product_id": "1", "amount": "100000", "term": "12", "income": "120000", "experience": "60",
                        "birth_date": "1985-01-01", "last_name": "КонтрольнаяФикстура", "first_name": "Тест", "middle_name": "",
                        "passport_series": "0000", "passport_number": "000002", "phone": "", "consent": "on", "payments": "0",
                        "history_months": "120"}
                html, path = call(client, "/new", form)
                require(path == "/app/2" and "КонтрольнаяФикстура" in html, "Basic create/read failed")
                result["checks"].update(login=True, create=True)
            with running(app, env, root / "basic-restart.log"):
                client = opener()
                _, path = call(client, "/login", {"login": "fixture_basic", "password": password})
                require(path == "/", "Basic restart login failed")
                html, _ = call(client, "/app/2")
                require("КонтрольнаяФикстура" in html, "Basic restart lost fixture application")
                result["checks"]["restart_persistence"] = True
            with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as c:
                require(c.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Basic SQLite integrity failed")
                require(c.execute("SELECT id,amount,status,recommendation_reason FROM applications WHERE id=1").fetchone() == (1, 50000.0, "rejected", None), "Basic migration altered old row")
                require(c.execute("SELECT count(*) FROM applications").fetchone()[0] == 2, "Basic records missing or duplicated")
            result["checks"]["legacy_schema_retained"] = True
        result["status"] = "passed"
    except BaseException:
        result["status"] = "failed"
        raise
    finally:
        with output.open("x", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
