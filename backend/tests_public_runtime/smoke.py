"""Stdlib smoke test of the exact source-allowlisted public runtime.

Run in the minimal venv from the repository root. No pytest/httpx/DB needed.
Use --image-root /app inside the Docker image to verify the image itself.
"""
import argparse
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

FILES = ("__init__.py", "public_server.py", "public_demo.py", "http_security.py",
         "operational_logging.py", "rate_limit.py", "request_limits.py", "public_demo.html",
         "public_demo_assets/monitoring.png", "public_demo_assets/portfolio.png",
         "public_demo_assets/workflow.png")
SHA = "df2b3bf69eef79353d8593c411eed96b7bd0a2bb"
FORBIDDEN = ("PIL", "fpdf", "lightgbm", "sqlalchemy", "psycopg", "alembic",
             "ldap3", "jwt", "apscheduler", "openpyxl", "creditdss.main", "creditdss.db",
             "creditdss.config", "creditdss.api", "creditdss.services", "creditdss.scheduler")


def image_tree(tmp: Path) -> Path:
    source = Path(__file__).resolve().parents[2]
    root = tmp / "image"
    for name in FILES:
        target = root / "creditdss" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / "backend/creditdss" / name, target)
    return root


def smoke(root: Path, tmp: Path) -> None:
    data_dir = tmp / "must_not_create"
    env = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1",
           "CREDITDSS_PUBLIC_READ_ONLY": "false",  # image cannot become full app
           "CREDITDSS_SECRET_KEY": "", "CREDITDSS_DATABASE_URL": "not-a-database",
           "CREDITDSS_ADMIN_PASSWORD": "", "CREDITDSS_DATA_DIR": str(data_dir),
           "CREDITDSS_SCORING_URL": "https://not-used.invalid",
           "CREDITDSS_LDAP_URL": "ldap://not-used.invalid",
           "CREDITDSS_SCHEDULER_ENABLED": "true", "CREDITDSS_RATE_LIMIT_ENABLED": "false",
           "CREDITDSS_RATE_LIMIT_REDIS_URL": "", "CREDITDSS_RATE_LIMIT_ORDINARY": "60",
           "CREDITDSS_RATE_LIMIT_AUTH": "10", "CREDITDSS_RATE_LIMIT_HEAVY": "30",
           "APP_REVISION": SHA}
    for path in (root / "creditdss").rglob("*"):
        if path.is_file():
            assert path.relative_to(root / "creditdss").as_posix() in FILES, path
    check_imports = """
import importlib.util
import sys
from creditdss.public_server import app
for module in %r:
    assert importlib.util.find_spec(module) is None, module
    assert not any(key == module or key.startswith(module + '.') for key in sys.modules), module
assert len(app.routes) == 6, [r.path for r in app.routes]
""" % (FORBIDDEN,)
    subprocess.run([sys.executable, "-c", check_imports], cwd=root, env=env, check=True)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (tmp / "public.log").open("w+", encoding="utf-8") as log:
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "creditdss.public_server:app",
                                 "--host", "127.0.0.1", "--port", str(port),
                                 "--no-access-log", "--http", "h11", "--ws", "none",
                                 "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"],
                                cwd=root, env=env, stdout=log, stderr=log)
        def request(path, method="GET", body=None, https=True):
            with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                headers = {"X-Forwarded-Proto": "https"} if https else {}
                with_connection.request(method, path, body=body, headers=headers)
                response = with_connection.getresponse()
                return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
            finally:
                with_connection.close()

        def verify_headers(headers, *, https=True):
            assert "frame-ancestors 'none'" in headers["content-security-policy"]
            assert headers["x-frame-options"] == "DENY"
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["referrer-policy"] == "same-origin"
            assert headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
            assert re.fullmatch(r"[a-f0-9]{32}", headers["x-request-id"])
            if https:
                assert headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
            else:
                assert "strict-transport-security" not in headers

        try:
            for _ in range(100):
                try:
                    status, headers, body = request("/api/health")
                    if status == 200:
                        break
                except OSError:
                    pass
                time.sleep(.1)
            else:
                raise RuntimeError("public uvicorn did not become ready")
            verify_headers(headers)
            assert json.loads(body) == {"status": "ok", "mode": "public_read_only",
                                        "version": "1.2.0", "revision": SHA}
            assert headers["cache-control"] == "no-store"
            assert not data_dir.exists()
            verify_headers(request("/api/health", https=False)[1], https=False)
            status, headers, body = request("/")
            assert status == 200 and body == (root / "creditdss/public_demo.html").read_bytes()
            verify_headers(headers)
            status, headers, body = request("/api/public-demo")
            assert status == 200 and json.loads(body)["mode"] == "public_read_only"
            assert json.loads(body)["decision_use"] is False
            verify_headers(headers)
            for name in FILES[8:]:
                path = "/public-assets/" + Path(name).name
                status, headers, body = request(path)
                verify_headers(headers)
                assert status == 200 and headers["content-type"] == "image/png"
                assert sha256(body).digest() == sha256((root / "creditdss" / name).read_bytes()).digest()
                status, headers, body = request(path, "HEAD")
                assert status == 200 and body == b""
            for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                status, headers, _ = request("/", method, b"not-json")
                assert status == 403
                verify_headers(headers)
            for path in ("/api/auth/token", "/api/applications", "/api/clients/1",
                         "/api/admin/backups", "/api/reports/portfolio?format=pdf",
                         "/api/docs", "/api/openapi.json", "/assets/index.js",
                         "/public-assets/%2e%2e/public_demo.html", "/api/health/",
                         "/private?secret=smoke-private-marker"):
                status, headers, _ = request(path)
                assert status == 403, path
                verify_headers(headers)
                assert headers["cache-control"] == "no-store"
            assert request("/api/public-demo?limit=99999")[0] == 422
            for _ in range(122):
                status, headers, _ = request("/unknown")
                if status == 429:
                    assert int(headers["retry-after"]) > 0
                    verify_headers(headers)
                    break
                assert status == 403
            else:
                raise AssertionError("rate limiter never triggered")
            assert request("/api/health")[0] == 200
            assert not data_dir.exists()
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        log.seek(0)
        trace = log.read()
        assert "smoke-private-marker" not in trace, trace
        assert '"component":"public_api"' in trace
    print("Public runtime smoke passed: 6 routes, exact UI/assets, headers, deny-by-default, rate limit, no operational modules")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image-root", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        smoke(args.image_root or image_tree(tmp), tmp)
