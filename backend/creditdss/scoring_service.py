"""Сервис скоринга (ПР 7-8, компонент scoring-service; А-1, И-2, Р-1).

Отдельный процесс: принимает versioned snapshot текущей транзакции либо ID уже зафиксированного
досье и возвращает PD, класс риска, ПДН, стоп-факторы и вклад факторов. При snapshot чтения БД нет.
Состояния не хранит, поэтому можно запускать несколько экземпляров за балансировщиком. Запуск: uvicorn creditdss.scoring_service:app --port 8001.
Сервис рассчитан на внутреннюю сеть; CREDITDSS_SCORING_KEY задаёт ключ, без которого запросы отклоняются.
"""
import asyncio
import hmac
import re
import logging

import anyio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field

from . import __version__, db
from .config import get_settings
from .errors import DomainError
from .services import scoring_client, scoring_snapshot
from .operational_logging import OperationalLoggingMiddleware, configure_logging, emit


@asynccontextmanager
async def lifespan(app):
    configure_logging()
    db.engine()  # инициализация до создания независимых рабочих сессий
    app.state.scoring_limiter = anyio.CapacityLimiter(get_settings().scoring_batch_workers)
    emit("service.started", component="scoring")
    try:
        yield
    finally:
        emit("service.stopped", component="scoring")

app = FastAPI(title="СППР «Кредитный скоринг» — сервис скоринга", version=__version__,
              docs_url="/docs", openapi_url="/openapi.json", lifespan=lifespan)
app.add_middleware(OperationalLoggingMiddleware, component="scoring")


class ScoreIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    application_id: int = Field(gt=0)
    snapshot: dict | None = None
    snapshot_sha256: str | None = None


class BatchScoreIn(BaseModel):
    application_ids: list[int] = Field(min_length=1, max_length=32)


@app.exception_handler(DomainError)
async def _domain(_, exc: DomainError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.message})


@app.exception_handler(RequestValidationError)
async def _invalid(_, exc):
    return JSONResponse(status_code=422, content={"detail": "Некорректный запрос скоринга"})


def _authenticate(x_service_key: str) -> None:
    key = get_settings().scoring_key
    if key and not hmac.compare_digest(x_service_key.encode(), key.encode()):
        raise HTTPException(401, "Неверный ключ сервиса")


def _evaluate(application_id: int) -> dict:
    with db.session() as s:
        return scoring_client.compute(s, application_id)


@app.post("/score", summary="Оценить заявку: PD, класс риска, ПДН, факторы")
def score(body: ScoreIn, x_service_key: str = Header(default="")):
    _authenticate(x_service_key)
    if body.snapshot is None and body.snapshot_sha256 is None:
        return _evaluate(body.application_id)
    if not get_settings().scoring_key:
        raise HTTPException(403, "Скоринг snapshot требует настроенного ключа сервиса")
    if body.snapshot is None or body.snapshot_sha256 is None or not re.fullmatch(r"[a-f0-9]{64}", body.snapshot_sha256):
        raise DomainError(scoring_snapshot.BAD_INPUT, 422)
    snapshot = scoring_snapshot.Snapshot.from_payload(body.snapshot)
    if (snapshot.payload()["application_id"] != body.application_id
            or not hmac.compare_digest(snapshot.sha256, body.snapshot_sha256)):
        raise DomainError(scoring_snapshot.BAD_INPUT, 422)
    return scoring_snapshot.response(snapshot)


@app.post("/score/batch", summary="Независимая оценка до 32 заявок")
async def score_batch(body: BatchScoreIn, request: Request, x_service_key: str = Header(default="")):
    _authenticate(x_service_key)
    if not get_settings().scoring_key:
        raise HTTPException(503, "Пакетный скоринг требует настроенного ключа сервиса")
    limiter = getattr(request.app.state, "scoring_limiter", None)
    if limiter is None:
        # Поддержка ASGI-клиентов без lifespan. До первого await это атомарно в event loop.
        db.engine()
        limiter = request.app.state.scoring_limiter = anyio.CapacityLimiter(get_settings().scoring_batch_workers)

    async def evaluate_one(application_id: int) -> dict:
        try:
            result = await anyio.to_thread.run_sync(_evaluate, application_id, limiter=limiter)
            return {"application_id": application_id, "status": "ok", "result": result}
        except DomainError as exc:
            return {"application_id": application_id, "status": "error", "code": exc.status}
        except Exception as exc:
            emit("scoring.batch_item_failed", level=logging.ERROR, component="scoring", error_type=type(exc).__name__)
            return {"application_id": application_id, "status": "error", "code": 500}

    return {"results": await asyncio.gather(*(evaluate_one(i) for i in body.application_ids))}


@app.get("/health")
def health():
    return {"status": "ok", "version": __version__}
