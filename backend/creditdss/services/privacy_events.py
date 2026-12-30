"""Closed technical-event vocabulary and safe views; no arbitrary payloads."""
import re

# code -> system, status, direction, fixed display text
EVENTS = {
    "bki.report_received": ("bki", "ok", "out", "Кредитный отчёт получен"),
    "bki.no_history": ("bki", "ok", "out", "Сведения о кредитной истории отсутствуют"),
    "bki.unavailable": ("bki", "error", "out", "БКИ временно недоступно"),
    "abs.profile_received": ("abs", "ok", "out", "Данные АБС получены"),
    "abs.profile_unavailable": ("abs", "error", "out", "АБС временно недоступна"),
    "abs.issue_failed": ("abs", "error", "out", "Операция выдачи не подтверждена"),
    "abs.issue_accepted": ("abs", "ok", "out", "АБС подтвердила оформление договора"),
    "abs.servicing_updated": ("abs", "ok", "in", "Сведения об обслуживании обработаны"),
    "abs.servicing_partial": ("abs", "warn", "in", "Часть договоров не найдена при обработке"),
    "scoring.reserve_network": ("scoring", "error", "out", "Технический сбой связи; использована резервная методика"),
    "scoring.reserve_5xx": ("scoring", "error", "out", "Технический сбой сервиса; использована резервная методика"),
    "scoring.input_rejected": ("scoring", "error", "out", "Входные данные скоринга отклонены"),
    "scoring.response_invalid": ("scoring", "error", "out", "Ответ скоринга не принят"),
    "scoring.configuration_invalid": ("scoring", "error", "out", "Ошибка конфигурации скоринга"),
    "notify.simulated": ("notify", "simulated", "out", "Уведомление сформировано в имитаторе; не доставлено"),
    "notify.queued": ("notify", "queued", "out", "Уведомление поставлено в очередь; доставка не подтверждена"),
    "notify.delivered": ("notify", "delivered", "out", "Доставка подтверждена провайдером"),
    "scheduler.other_completed": ("scheduler", "ok", "out", "Задача планировщика завершена"),
    "scheduler.other_failed": ("scheduler", "error", "out", "Задача планировщика не завершена"),
    "scheduler.retry_completed": ("scheduler", "ok", "out", "Задача повторных запросов завершена"),
    "scheduler.retry_failed": ("scheduler", "error", "out", "Задача повторных запросов не завершена"),
    "scheduler.monitor_completed": ("scheduler", "ok", "out", "Задача мониторинга завершена"),
    "scheduler.monitor_failed": ("scheduler", "error", "out", "Задача мониторинга не завершена"),
    "scheduler.backup_completed": ("scheduler", "ok", "out", "Задача резервного копирования завершена"),
    "scheduler.backup_failed": ("scheduler", "error", "out", "Задача резервного копирования не завершена"),
}
SYSTEMS = {v[0] for v in EVENTS.values()}
STATUSES = {v[1] for v in EVENTS.values()}


def safe_integration(row) -> dict:
    item = EVENTS.get(row.event_code)
    if item is None:
        system = row.system if row.system in SYSTEMS else "unknown"
        direction = row.direction if row.direction in ("in", "out") else "unknown"
        status = "unknown"
        code, message, correlation = "legacy_unknown", "Историческое событие: исходный текст скрыт", None
    else:
        system, status, direction, message = item
        code = row.event_code
        correlation = row.correlation_id if re.fullmatch(r"[a-f0-9]{32}", row.correlation_id or "") else None
    return {"id": row.id, "created_at": row.created_at, "system": system, "direction": direction,
            "status": status, "message": message, "event_code": code, "correlation_id": correlation}


REFUSAL_REASONS = {
    "not_disclosed": "Причина отказа не раскрывается в уведомлении.",
    "eligibility": "Заявка не соответствует действующим требованиям кредитования.",
    "insufficient_verification": "Не удалось подтвердить необходимую информацию.",
    "affordability": "По результатам проверки не подтверждена возможность обслуживания кредита.",
}


def notification_view(row, masked: bool) -> dict:
    # Old "sent" was written without delivery evidence; never mislabel it.
    status = row.status if row.status in ("simulated", "queued", "delivered") else "legacy_unknown"
    legacy = status == "legacy_unknown"
    return {"channel": row.channel if row.channel in ("sms", "email") else "unknown",
            "recipient": "***" if masked or legacy else row.recipient,
            "text": ("Историческое уведомление: доставка не подтверждена" if legacy
                     else "***" if masked else row.text),
            "status": status, "created_at": row.created_at}
