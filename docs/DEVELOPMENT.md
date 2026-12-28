# Онбординг разработчика

## Компоненты

- `backend/creditdss/api`: HTTP, роли, валидация; `services`: потоки заявок, БКИ/АБС, расчёт и наблюдение, отчёты; `scoring`: признаки, стоп-факторы, карта и метрики; `models.py/migrations`: PostgreSQL/SQLite.
- `frontend/src/pages`: React, карточка/реестры/мониторинг; `deploy`: контейнеры, прокси и инфраструктурные настройки. `research/ml`: отдельные ML-эксперименты и ONNX реестр, не подменяет production карту.
- [ADR](ADR-001-scorecard.md), [архитектурные схемы](../diagrams/), [планировщик и интеграции](INTEGRATION.md), [runbook](RUNBOOK.md).

## Окружение

CI Linux: Python 3.12 и Node 22, backend lock с хэшами, npm lock. Не использовать текущую рабочую БД. Из корня:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
cd backend
pip install --require-hashes -r requirements-dev-linux.lock
pip install --no-deps -e .
pytest -q
cd ../frontend
npm ci
npm run build
cd ..
make reproduce
make reproduce-contracts
```

Backend pytest выполнять **до** frontend build в том же checkout (или в отдельном): при наличии собранной статики SPA catch-all перехватывает диагностические маршруты теста структурного журнала. GitHub Actions разделяет build и backend jobs.

Для PostgreSQL тестов использовать только выделенную disposable БД и `CREDITDSS_TEST_DATABASE_URL` (функциональные тесты создают и удаляют собственные временные базы). Никогда не указывать настоящий URL Render. Для локального запуска см. README и `creditdss --help`; демогенератор — только пустая имитационная БД, не рабочие данные. Планировщик отлаживать при выключенном фоне в тестах (`CREDITDSS_SCHEDULER_ENABLED=false`, fixture) и вызывать конкретный job через тест; проверить лог, а не ручную коррекцию статусов. CI PostgreSQL и Redis отдельно от SQLite.

Devcontainer и полная i18n/a11y сертификация не добавлены. Команды для Windows аналогичны (PowerShell activation; `python tools/reproduce.py` без make).
