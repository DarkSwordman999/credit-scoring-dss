"""Public showcase is isolated from operational DB, authentication and routes."""
import os
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest

from creditdss import db
from creditdss.config import get_settings
from creditdss.main import create_app
from creditdss.public_demo import PUBLIC_PATHS


@pytest.fixture
def public_client(monkeypatch, tmp_path):
    import creditdss.main as main
    import creditdss.scheduler as scheduler

    def forbidden(*args, **kwargs):
        pytest.fail("public viewer must not reach operational API, DB or scheduler")

    monkeypatch.setenv("CREDITDSS_PUBLIC_READ_ONLY", "true")
    monkeypatch.setenv("CREDITDSS_ENVIRONMENT", "production")
    monkeypatch.setenv("CREDITDSS_SECRET_KEY", "")
    monkeypatch.setenv("CREDITDSS_SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("CREDITDSS_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("CREDITDSS_DATABASE_URL", "postgresql://not-used/invalid")
    monkeypatch.setenv("CREDITDSS_LDAP_URL", "ldap://not-used")
    monkeypatch.setenv("CREDITDSS_ABS_API_KEY", "not-used")
    monkeypatch.setenv("CREDITDSS_SCORING_URL", "https://not-used")
    data_dir = tmp_path / "must-not-create"
    monkeypatch.setenv("CREDITDSS_DATA_DIR", str(data_dir))
    get_settings.cache_clear()
    monkeypatch.setattr(main, "_routers", forbidden)
    monkeypatch.setattr(db, "engine", forbidden)
    monkeypatch.setattr(db, "configure", forbidden)
    monkeypatch.setattr(db, "session", forbidden)
    monkeypatch.setattr(scheduler, "start", forbidden)
    try:
        app = create_app()
        settings = get_settings()
        assert not settings.scheduler_enabled
        assert not settings.ldap_url
        assert not settings.abs_api_key
        assert not settings.scoring_url
        assert {route.path for route in app.routes} == PUBLIC_PATHS
        with TestClient(app, base_url="https://testserver") as client:
            yield client
        assert not data_dir.exists()
        assert app.state.scheduler is None
    finally:
        get_settings.cache_clear()


def test_public_surface_and_no_credentials(public_client):
    page = public_client.get("/")
    assert page.status_code == 200 and "публичная витрина" in page.text.lower()
    assert "Не для реальных решений по кредитам" in page.text
    assert "admin/admin" not in page.text
    assert "<form" not in page.text.lower()
    assert "Content-Security-Policy" in page.headers
    assert page.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    assert page.headers["Cache-Control"] == "no-store"
    health = public_client.get("/api/health").json()
    assert health["status"] == "ok" and health["mode"] == "public_read_only"
    overview = public_client.get("/api/public-demo").json()
    assert overview["access"] == "anonymous_viewer" and overview["mode"] == "public_read_only"
    assert overview["bank_validation"] is False
    assert overview["example"] == {
        "source": "synthetic_demonstration", "mean_pd_percent": 3.66,
        "observed_default_percent": 7.77, "matured_loans": 2240,
    }
    for path in PUBLIC_PATHS:
        assert public_client.head(path).status_code == 200
        assert public_client.head(path).content == b""
    for path in ("/public-assets/monitoring.png", "/public-assets/portfolio.png", "/public-assets/workflow.png"):
        image = public_client.get(path)
        assert image.status_code == 200 and image.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_public_rejects_all_operational_routes_before_auth_or_db(public_client):
    # Existing bearer/API credentials do not open even a read path.
    headers = {"Authorization": "Bearer legacy-privileged-token", "X-API-Key": "legacy-integration-key"}
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
        for path in (*PUBLIC_PATHS, "/api/auth/token", "/api/auth/password", "/api/applications",
                     "/api/applications/1/register", "/api/applications/1/decision", "/api/applications/1/issue",
                     "/api/applications/1/documents", "/api/integration/abs/loans", "/api/admin/backups",
                     "/api/models/monitoring", "/api/models/1/publish", "/api/nsi/products"):
            response = public_client.request(method, path, headers=headers)
            assert response.status_code == 403, (method, path, response.status_code)
    for path in ("/api/auth/me", "/api/clients", "/api/clients/1",
                 "/api/applications/clients/search?passport=1234", "/api/applications/1",
                 "/api/applications/1/history", "/api/applications/1/documents/1", "/api/loans",
                 "/api/dashboard", "/api/admin/users", "/api/admin/audit?format=xlsx",
                 "/api/admin/backups/foo", "/api/admin/demo-users", "/api/operations/audit",
                 "/api/reports/portfolio?format=xlsx", "/api/data/tables", "/api/data/tables/clients",
                 "/api/models", "/api/models/1", "/api/nsi/stoplist", "/api/docs", "/api/openapi.json",
                 "/assets/index.js", "/public-assets/private.png", "/api/health/",
                 "/api/%61dmin/users", "/public-assets/%2e%2e/public_demo.html", "/applications/1"):
        response = public_client.get(path, headers=headers, follow_redirects=False)
        assert response.status_code == 403, (path, response.status_code)
        assert response.headers["Cache-Control"] == "no-store"


def test_public_render_entrypoint_does_not_provision_or_migrate(tmp_path):
    """Use executable stubs, not a live PostgreSQL server or live Render."""
    if not shutil.which("sh"):
        pytest.skip("POSIX shell startup test")
    uvicorn = tmp_path / "uvicorn"
    python = tmp_path / "python"
    python.write_text("#!/bin/sh\nexit 99\n")
    uvicorn.write_text(
        '#!/bin/sh\n'
        '[ -z "${CREDITDSS_DATABASE_URL:-}" ] && '
        '[ -z "${CREDITDSS_RENDER_INSTANCE_URL:-}" ] && '
        '[ -z "${CREDITDSS_ADMIN_PASSWORD:-}" ] && '
        '[ -z "${CREDITDSS_ABS_API_KEY:-}" ] && '
        '[ "$CREDITDSS_SCHEDULER_ENABLED" = "false" ] || exit 98\n'
        'printf "%s" "$1"\n'
    )
    uvicorn.chmod(0o755)
    python.chmod(0o755)
    deploy = Path(__file__).resolve().parents[2] / "deploy" / "start-render.sh"
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
           "CREDITDSS_PUBLIC_READ_ONLY": "True", "CREDITDSS_DATABASE_URL": "not-used",
           "CREDITDSS_RENDER_INSTANCE_URL": "not-used", "CREDITDSS_ADMIN_PASSWORD": "not-used",
           "CREDITDSS_ABS_API_KEY": "not-used"}
    result = subprocess.run(["sh", str(deploy)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "creditdss.main:app"


def test_forbidden_public_paths_are_also_rate_limited(monkeypatch):
    monkeypatch.setenv("CREDITDSS_PUBLIC_READ_ONLY", "true")
    monkeypatch.setenv("CREDITDSS_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("CREDITDSS_RATE_LIMIT_ORDINARY", "2")
    monkeypatch.setenv("CREDITDSS_RATE_LIMIT_REDIS_URL", "")
    get_settings.cache_clear()
    try:
        with TestClient(create_app()) as client:
            # Unknown or forbidden API requests share the ordinary limiter.
            assert client.get("/api/admin/users").status_code == 403
            assert client.get("/api/admin/users").status_code == 403
            response = client.get("/api/admin/users")
            assert response.status_code == 429
            assert response.headers["Retry-After"]
    finally:
        get_settings.cache_clear()
