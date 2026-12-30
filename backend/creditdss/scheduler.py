"""Планировщик задач: повторные запросы в БКИ и АБС (С-3), ежемесячный мониторинг методики (С-15),
ежедневная резервная копия БД (Н-1)."""
import logging
from time import perf_counter

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import audit, db
from .config import get_settings
from .operational_logging import configure_logging, emit

log = logging.getLogger("creditdss.scheduler")


def _job(name: str, mode: str = "immediate"):
    def wrap(fn):
        def run():
            begun = perf_counter()
            s = db.session(mode)
            try:
                msg = fn(s)
                if msg:
                    audit.integration(s, {"job_retry": "scheduler.retry_completed",
                                          "job_monitor": "scheduler.monitor_completed",
                                          "job_backup": "scheduler.backup_completed"}.get(fn.__name__, "scheduler.other_completed"))
                s.commit()
                emit("job.completed", component="scheduler", job=fn.__name__,
                     duration_ms=round((perf_counter() - begun) * 1000, 3))
            except Exception as e:  # задача не должна ронять планировщик
                s.rollback()
                emit("job.failed", level=logging.ERROR, component="scheduler", job=fn.__name__,
                     error_type=type(e).__name__, duration_ms=round((perf_counter() - begun) * 1000, 3))
                try:
                    audit.integration(s, {"job_retry": "scheduler.retry_failed",
                                          "job_monitor": "scheduler.monitor_failed",
                                          "job_backup": "scheduler.backup_failed"}.get(fn.__name__, "scheduler.other_failed"))
                    s.commit()
                except Exception as audit_error:
                    s.rollback()
                    emit("job.audit_failed", level=logging.ERROR, component="scheduler", job=fn.__name__,
                         error_type=type(audit_error).__name__)
            finally:
                s.close()
        run.__name__ = name
        return run
    return wrap


@_job("повторные запросы в БКИ и АБС")
def job_retry(s):
    from .services import applications
    n = applications.retry_due(s)
    return f"заявок: {n}" if n else ""


@_job("мониторинг методики", mode="deferred")
def job_monitor(s):
    from .services import methodology
    rep = methodology.monitor(s, methodology.previous_month())
    return f"{rep.period}: PSI {rep.psi}, Gini {rep.gini}, оповещений {len(rep.alerts)}"


@_job("резервная копия")
def job_backup(s):
    from .services import backup
    return f"создана {backup.make().name}"


def job_scoring():
    """Separate short transactions; never decorate with _job (session spans work)."""
    from .services import scoring_jobs
    try:
        count = scoring_jobs.process_bounded()
        if count:
            emit("scoring.jobs_processed", component="scheduler", count=count)
    except Exception as exc:
        # A process/DB interruption leaves the lease recoverable.
        emit("scoring.job_worker_failed", level=logging.ERROR, component="scheduler",
             error_type=type(exc).__name__)


def _add_jobs(sched) -> None:
    tz = get_settings().timezone
    sched.add_job(job_retry, IntervalTrigger(minutes=1), id="retry")
    # Drain already queued work even if enqueue flag is turned off.
    sched.add_job(job_scoring, IntervalTrigger(seconds=5), id="scoring_jobs",
                  max_instances=1, coalesce=True)
    sched.add_job(job_monitor, CronTrigger(day=1, hour=4, minute=0, timezone=tz), id="monitor", coalesce=True,
                  misfire_grace_time=24 * 3600)
    sched.add_job(job_backup, CronTrigger(hour=2, minute=0, timezone=tz), id="backup", coalesce=True,
                  misfire_grace_time=6 * 3600)


def start(paused: bool = False) -> BackgroundScheduler:
    """Планировщик внутри веб-сервера (однопроцессная установка, Windows-версия)."""
    configure_logging()
    sched = BackgroundScheduler(timezone=get_settings().timezone)
    _add_jobs(sched)
    sched.start(paused=paused)
    return sched


def run_forever() -> None:
    """Отдельный процесс-планировщик (docker-compose, сервис scheduler)."""
    configure_logging()
    sched = BlockingScheduler(timezone=get_settings().timezone)
    _add_jobs(sched)
    emit("service.started", component="scheduler")
    sched.start()
