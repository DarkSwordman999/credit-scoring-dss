"""Приложение FastAPI: REST API (OpenAPI 3 — /api/docs, И-1) и веб-интерфейс АРМ."""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from .request_limits import RequestLimitsMiddleware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text

from . import __version__, db
from .config import get_settings
from .errors import DomainError
from .http_security import SecurityHeadersMiddleware, swagger_response, revision, HSTS
from .rate_limit import RateLimitMiddleware
from .login_limit import LoginLimiter
from .operational_logging import OperationalLoggingMiddleware, configure_logging, emit

STATIC = Path(__file__).resolve().parent / "static"


def _routers():
    from .api import (admin, applications, auth, clients, dashboard, data, integration, loans, methodology, nsi,
                      reports)
    return [admin.operations] + [m.router for m in (auth, applications, clients, loans, methodology, nsi, reports, admin, data, integration,
                               dashboard)]


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    s = get_settings()
    if not s.public_read_only:
        s.ensure_dirs()
    app.state.scheduler = None
    if s.scheduler_enabled and not s.public_read_only:
        from .scheduler import start
        app.state.scheduler = start()
    emit("service.started", component="api", revision=revision())
    try:
        yield
    finally:
        if app.state.scheduler is not None:
            app.state.scheduler.shutdown(wait=False)
        emit("service.stopped", component="api")


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="СППР «Кредитный скоринг» — API", version=__version__, lifespan=lifespan,
                  description="Поддержка принятия решений по оценке кредитоспособности физических лиц. "
                              "Сервис скоринга — отдельный процесс creditdss.scoring_service, метод POST /score.",
                  debug=False, docs_url=None, redoc_url=None,
                  openapi_url=None if s.public_read_only else "/api/openapi.json")
    app.state.login_limiter = LoginLimiter()


    if not s.public_read_only:
        @app.get("/api/docs", include_in_schema=False)
        def docs():
            return swagger_response(openapi_url=app.openapi_url, title=app.title + " — API")

    if s.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in s.cors_origins.split(",")],
                           allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Request-ID", "X-Export-ID"])

    app.add_middleware(RequestLimitsMiddleware)
    if s.public_read_only:
        from .public_demo import PublicReadOnlyMiddleware
        # Rate limiting remains outside this early, body-free gate.
        app.add_middleware(PublicReadOnlyMiddleware)
    app.add_middleware(RateLimitMiddleware, namespace="creditdss", enabled=s.rate_limit_enabled,
                       ordinary=s.rate_limit_ordinary, auth=s.rate_limit_auth, heavy=s.rate_limit_heavy,
                       redis_url=s.rate_limit_redis_url, production=s.environment.lower() == "production")
    app.add_middleware(SecurityHeadersMiddleware, csp=s.csp_policy, hsts_enabled=s.use_hsts)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]})

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        headers = {"Content-Security-Policy": s.csp_policy, "X-Content-Type-Options": "nosniff",
                   "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
                   "Permissions-Policy": "camera=(), microphone=(), geolocation=()"}
        if s.use_hsts and request.url.scheme == "https":
            headers["Strict-Transport-Security"] = HSTS
        return JSONResponse({"detail": "Внутренняя ошибка сервера"}, 500, headers=headers)

    @app.exception_handler(DomainError)
    async def _domain(_: Request, exc: DomainError):
        return JSONResponse(status_code=exc.status, content={"detail": exc.message, **exc.data})

    app.add_middleware(OperationalLoggingMiddleware, error_response=_unexpected)

    if s.public_read_only:
        # Do not mount operational routes, auth, SPA, exports, or DB-backed health.
        from .public_demo import add_public_routes
        add_public_routes(app)
        return app

    for r in _routers():
        app.include_router(r)

    @app.get("/api/health", tags=["Служебное"])
    def health():
        with db.engine().connect() as c:
            c.execute(text("SELECT 1"))
        return JSONResponse({"status": "ok", "version": __version__, "revision": revision()},
                            headers={"Cache-Control": "no-store"})

    if (STATIC / "index.html").exists():
        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            if path == "api" or path.startswith("api/"):
                raise HTTPException(404, "Не найдено")
            f = (STATIC / path).resolve()
            if path and f.is_file() and STATIC in f.parents:
                return FileResponse(f)
            return FileResponse(STATIC / "index.html")
    return app


app = create_app()
