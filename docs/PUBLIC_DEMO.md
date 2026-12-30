# Публичная витрина CreditDSS (только чтение)

**Статус:** отдельный opt-in режим реализован в коде и локально проверен. Действующий Render-сервис и его БД не переключались, учётные данные не изменялись. Режим не включён в Blueprint автоматически; изменение настройки в сервисе и новый деплой следует выполнить отдельно с разрешения владельца.

## Что увидит посетитель

При `CREDITDSS_PUBLIC_READ_ONLY=true` любой посетитель — **анонимный наблюдатель**, без аккаунта, пароля, JWT и доступа к данным. Витрина показывает описание процесса, существующую схему, исторические агрегированные снимки реального интерфейса (из прежнего синтетического демопрогона) и фиксированную диагностику PD из [ROLE_TEST_RUN.md](ROLE_TEST_RUN.md). Снимки `portfolio.png` и `monitoring.png` в публичных ассетах — обрезанные оригиналы из `diagrams/manuals/screens/scr_loans.png` и `scr_monitoring.png`: удалены шапка с именем сотрудника и индивидуальные строки. Это не новые результаты и не банковская валидация. Нет интерактивного рабочего процесса или сбора пользовательских данных.

Это намеренный компромисс: максимально безопасный внешний показ возможностей и полноценный интерактивный **локальный** стенд. Роли, API и обычный запуск остаются прежними при выключенной настройке; существующая БД не очищается.

## Граница доступа

- Exact allowlist: `GET` и `HEAD` для `/`, `/api/health`, `/api/public-demo`, `/public-assets/monitoring.png`, `/public-assets/portfolio.png`, `/public-assets/workflow.png`. Любые прочие методы/пути, включая POST входа и даже GET экспорта, файлов досье, клиентов, пользователей и Swagger, отвечают 403 до обработки тела и бизнес-логики (при превышении лимита запросов — штатный 429).
- В публичном режиме операционные роутеры и SPA вообще не монтируются. JWT и API-ключи от прежнего стенда не открывают никаких дополнительных прав, запросы БКИ/АБС и планировщик недоступны. Никакой выборки из БД: health проверяет только доступность витрины, возвращает `mode: public_read_only`.
- Render-скрипт в этом режиме **не выполняет** provision, миграции, bootstrap или seed; удаляет из окружения процесса известные параметры подключения и учётных данных. Если ранее подключённая БД существует, все заявки и журнал остаются на месте. HTTP-проверки проходят с защитными заголовками, логи и ограничитель запросов работают; служебные счётчики rate limiting не являются банковскими данными.
- Это ограничение HTTP-поверхности и запуска, не механизм защиты от администратора хоста. Не хранить реальные данные на публичной инфраструктуре. Для максимальной изоляции не передавать публичному сервису доступ к банковской БД вообще; на уже подключённом сервисе сначала согласовать изменения конфигурации с владельцем.

## Запуск локально без БД

После установки пакета из `backend`:

```bash
CREDITDSS_PUBLIC_READ_ONLY=true creditdss run --host 127.0.0.1 --port 8000
```

В PowerShell:

```powershell
$env:CREDITDSS_PUBLIC_READ_ONLY = "true"
creditdss run --host 127.0.0.1 --port 8000
```

Для возврата к полной локальной демонстрации остановить процесс, убрать эту переменную (PowerShell: `Remove-Item Env:CREDITDSS_PUBLIC_READ_ONLY`) и использовать обычный запуск и локальные демонстрационные учётные данные из вывода `creditdss demo` на отдельной демобазе. Не выполнять reset ради переключения; это не требуется.

## Контролируемое переключение Render

1. Установить код с этой доработкой и согласовать перевод существующего стенда в режим только чтения. Не менять `render.yaml` автоматически.
2. В переменных нужного сервиса задать `CREDITDSS_PUBLIC_READ_ONLY=true` и `CREDITDSS_SCHEDULER_ENABLED=false`. Для новой отдельной витрины не подключать PostgreSQL, LDAP и секреты интеграций вообще. Для существующего сервиса не удалять БД или данные; изменение привязки и ротацию прежних паролей согласовать отдельно. Публичный режим не использует операционные секреты.
3. Выполнить один согласованный деплой. Через HTTPS проверить:

```bash
curl -fsS https://<service>/api/health
curl -fsS https://<service>/api/public-demo
curl -i https://<service>/api/clients
curl -i https://<service>/api/admin/demo-users
curl -i -X POST https://<service>/api/applications -H 'Content-Type: application/json' -d '{}'
curl -i -X POST https://<service>/api/auth/token -d 'username=invalid&password=invalid'
```

Ожидается 200 для health/overview с `mode: public_read_only` и 403 для всех остальных примеров. Проверить главную страницу и три изображения, CSP/HSTS и отсутствие операционных роутеров/учётных данных. Не проверять рабочие мутации на действующем стенде до подтверждения `mode: public_read_only`; никакие реальные ключи для теста не нужны.

## English

The opt-in public mode is a separate **anonymous read-only showcase**, not a shared login. It serves only a fixed overview, archived aggregate UI screenshots with personal identifiers removed, and a health endpoint. Only exact GET/HEAD paths listed above are allowed; every other request (including former logins, integrations, clients, exports and business writes) returns HTTP 403. Operational routes, database access/bootstrap, and scheduler are absent. The local interactive five-role demo is unchanged.

This is a deliberate security compromise, not a fully interactive public DSS and not proof of banking validity. The current live Render service and database have **not** been switched or modified. On an approved deployment, set `CREDITDSS_PUBLIC_READ_ONLY=true`, disable the scheduler, keep the existing database intact, and avoid attaching operational credentials to a dedicated public instance. Verify the mode via HTTPS health and the expected 403 responses once the approved deployment finishes.
