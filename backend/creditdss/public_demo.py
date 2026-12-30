"""Anonymous read-only showcase: intentionally disconnected from the operational DSS."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import __version__
from .http_security import revision

# Exact paths, not prefixes. Keep the public surface fail-closed when operational
# routes are added in the future; no form, token, export or upload path is allowed.
PUBLIC_ASSETS = ("monitoring.png", "portfolio.png", "workflow.png")
PUBLIC_PATHS = frozenset({"/", "/api/health", "/api/public-demo",
                          *(f"/public-assets/{name}" for name in PUBLIC_ASSETS)})
PUBLIC_METHODS = frozenset({"GET", "HEAD"})
NO_STORE = {"Cache-Control": "no-store"}
DOCUMENT = Path(__file__).with_name("public_demo.html")
ASSETS = Path(__file__).with_name("public_demo_assets")

# Fixed aggregates from the existing *synthetic* report, never live DB rows.
# The source is external documentation bundled in the project repository.
OVERVIEW = {
    "mode": "public_read_only",
    "access": "anonymous_viewer",
    "bank_validation": False,
    "decision_use": False,
    "example": {
        "source": "synthetic_demonstration",
        "mean_pd_percent": 3.66,
        "observed_default_percent": 7.77,
        "matured_loans": 2240,
    },
    "report": "https://github.com/DarkSwordman999/credit-scoring-dss/blob/main/docs/ROLE_TEST_RUN.md",
    "validation_plan": "https://github.com/DarkSwordman999/credit-scoring-dss/blob/main/docs/VALIDATION_PLAN.md",
}


class PublicReadOnlyMiddleware:
    """Reject before any body parsing, authentication, DB session or handler."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (
            scope["method"] not in PUBLIC_METHODS or scope["path"] not in PUBLIC_PATHS
        ):
            return await JSONResponse(
                {"detail": "Публичная витрина доступна только для просмотра"},
                status_code=403,
                headers=NO_STORE,
            )(scope, receive, send)
        return await self.app(scope, receive, send)


def add_public_routes(app: FastAPI) -> None:
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def showcase():
        return HTMLResponse(DOCUMENT.read_text(encoding="utf-8"), headers=NO_STORE)

    # Fixed allowlist plus file names known at import time; never serve the
    # operational frontend asset directory or resolve user-supplied filenames.
    def picture(name: str):
        return FileResponse(ASSETS / name, media_type="image/png", headers=NO_STORE)

    @app.api_route("/public-assets/monitoring.png", methods=["GET", "HEAD"], include_in_schema=False)
    def monitoring_picture():
        return picture("monitoring.png")

    @app.api_route("/public-assets/portfolio.png", methods=["GET", "HEAD"], include_in_schema=False)
    def portfolio_picture():
        return picture("portfolio.png")

    @app.api_route("/public-assets/workflow.png", methods=["GET", "HEAD"], include_in_schema=False)
    def workflow_picture():
        return picture("workflow.png")

    @app.api_route("/api/public-demo", methods=["GET", "HEAD"], include_in_schema=False)
    def public_overview():
        return JSONResponse(OVERVIEW, headers=NO_STORE)

    @app.api_route("/api/health", methods=["GET", "HEAD"], include_in_schema=False)
    def public_health():
        # This checks only the public surface. Operational DB readiness is neither
        # required nor claimed by this distinct mode.
        return JSONResponse(
            {"status": "ok", "mode": "public_read_only", "version": __version__, "revision": revision()},
            headers=NO_STORE,
        )
