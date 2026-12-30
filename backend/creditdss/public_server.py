"""Dedicated public-only viewer runtime. Never imports the operational DSS.

This is a fixed, opt-in deployment target, not a configurable full server.
Only public assets, a public health check, and the published example
aggregates are available. No database or application secrets are required.
"""
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .http_security import DEFAULT_CSP, HSTS, SecurityHeadersMiddleware, revision
from .operational_logging import OperationalLoggingMiddleware, configure_logging, emit
from .public_demo import PublicReadOnlyMiddleware, add_public_routes
from .rate_limit import RateLimitMiddleware
from .request_limits import RequestLimitsMiddleware


def _limit(name: str, default: int) -> int:
    value = int(os.getenv("CREDITDSS_RATE_LIMIT_" + name, str(default)))
    if not 1 <= value <= 10000:
        raise ValueError("Invalid public rate-limit setting")
    return value


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    emit("service.started", component="public_api", revision=revision())
    try:
        yield
    finally:
        emit("service.stopped", component="public_api")


def create_public_app() -> FastAPI:
    app = FastAPI(title="СППР «Кредитный скоринг» — публичная витрина",
                  version=__version__, lifespan=lifespan, debug=False,
                  docs_url=None, redoc_url=None, openapi_url=None)

    # Keep the operational public-mode middleware order. The exact-path
    # read-only gate executes before body parsing and the limiter is outside it.
    app.add_middleware(RequestLimitsMiddleware)
    app.add_middleware(PublicReadOnlyMiddleware)
    app.add_middleware(RateLimitMiddleware, namespace="creditdss-public", enabled=True,
                       ordinary=_limit("ORDINARY", 60), auth=_limit("AUTH", 10),
                       heavy=_limit("HEAVY", 30),
                       redis_url=os.getenv("CREDITDSS_RATE_LIMIT_REDIS_URL", ""),
                       production=True)
    # HSTS is sent only on an HTTPS ASGI scheme from a trusted proxy.
    app.add_middleware(SecurityHeadersMiddleware, csp=DEFAULT_CSP, hsts_enabled=True)

    async def unexpected(request: Request, exc: Exception):
        headers = {"Content-Security-Policy": DEFAULT_CSP, "X-Content-Type-Options": "nosniff",
                   "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
                   "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
                   "Cache-Control": "no-store"}
        if request.url.scheme == "https":
            headers["Strict-Transport-Security"] = HSTS
        return JSONResponse({"detail": "Внутренняя ошибка сервера"}, 500, headers=headers)

    app.add_middleware(OperationalLoggingMiddleware, error_response=unexpected, component="public_api")
    add_public_routes(app)
    return app


app = create_public_app()
