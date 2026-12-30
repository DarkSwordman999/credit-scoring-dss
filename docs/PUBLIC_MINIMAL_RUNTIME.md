# Изолированный минимальный runtime публичной витрины

## Что проверено

На основании исходников `df2b3bf69eef79353d8593c411eed96b7bd0a2bb`
операционная версия Python приложения использует `fpdf2` в экспортных
отчётах (`api/reports.py → services/pdf.py`). Установленная метаинформация
fpdf2 2.9.0 требует Pillow (!=9.2.*, >=8.3.2). Удалить Pillow из полного
runtime без нарушения зависимости нельзя. LightGBM относится к отдельным
исследовательским окружениям, отсутствует в полном backend lock и также
не нужен для витрины.

Проверка старого read-only режима `creditdss.main:app` на реальных
HTTP-вызовах показала, что PIL/fpdf и операционные маршруты/планировщик
не импортируются, но импортируются SQLAlchemy и `creditdss.db`.
То есть существующая витрина уже ограничивает доступ, однако образ
устанавливает библиотеки полного приложения. Отсутствие импорта Pillow
не закрывает уязвимость установленной зависимости.

## Новый отдельный target (opt-in)

`deploy/Dockerfile.public` — необязательный минимальный образ только для
публичной демонстрации. Он не меняет `deploy/Dockerfile.render`, конфиг
Render, полный Docker backend, локальные пять ролей, исследовательские
окружения или существующие lock-файлы. В образ копируется только
явный whitelist Python-модулей и тот же HTML/три проверенных PNG.
Невозможно включить операционный режим через переменные окружения.

- Те же 6 GET/HEAD маршрутов: `/`, `/api/health`, `/api/public-demo`, 3 PNG.
- Те же данные, оформление и ограничения. Внешние интеграции, SQL,
  почта, учётные записи, операции скоринга, экспорт, парсинг
  прикреплённых файлов, миграция и секреты приложения не нужны.
- Применены существующие middleware допуска по whitelist, ограничений
  запроса, rate limit и заголовков безопасности. Rate limit включён
  всегда, обычные лимиты 60/10/30 в минуту; для одного процесса локальная
  память, перед масштабированием можно настроить общий Redis только
  для rate limiting (`CREDITDSS_RATE_LIMIT_REDIS_URL`), без зависимости
  от операционной БД. При недоступности настроенного общего
  ограничителя прежний middleware возвращает 503, не снимает защиту.
- Логирование не содержит исходные query-параметры, сохраняет серверный
  request ID. HSTS выдаётся только для HTTPS-схемы, которую Uvicorn
  определил через доверенный прокси. По умолчанию доверен лишь
  127.0.0.1. Настройку `FORWARDED_ALLOW_IPS` нужно согласовать со схемой
  прокси конкретного хостинга; не выставлять "*" без подтверждения, что
  прямой доступ к Uvicorn невозможен.
- Один непривилегированный пользователь, h11 HTTP, без WebSocket.
  Не создаёт data/secret.key, не требует operational credentials.
  Полный API и процесс запуска не входят в образ.

## Lock и аудит

Отдельный `backend/requirements-public-linux.lock` — 15 пакетов вместо
43 в полном runtime, точные версии и SHA-256 исходных wheels из
существующего lock; `uvicorn` без extras, поскольку WebSocket и reload
не требуется. При плановом обновлении использовать `requirements-public.in`
и `pip-compile --generate-hashes --output-file=requirements-public-linux.lock requirements-public.in`
в Linux/Python 3.12; повторить установку, pip check, аудит и smoke-тест.
Закрытие зависимостей подтверждено на чистом Python 3.12:

```bash
cd backend
python -m venv .venv-public
.venv-public/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-public-linux.lock
.venv-public/bin/python -m pip check
cd ..
backend/.venv-public/bin/python backend/tests_public_runtime/smoke.py
```

Отдельный инструмент аудита (не устанавливается в runtime):

```bash
pip-audit --disable-pip --no-deps --require-hashes -r backend/requirements-public-linux.lock
```

Результат 30.12.2026: "No broken requirements found"; pip-audit 2.10.1
отдельного lock: "No known vulnerabilities found". Это снимок базы
известных уязвимостей, не доказательство отсутствия всех рисков.
Полный runtime/dev lock продолжают аудитироваться без исключений;
уязвимость Pillow полного окружения **не считается исправленной**.
Аудит Python-пакетов не заменяет проверку базового OCI-образа и ОС.

## Доставка и проверка контейнера (после отдельно подтверждённого переключения)

```bash
docker build --file deploy/Dockerfile.public --tag creditdss-public:local .
docker run --rm --read-only --tmpfs /tmp:rw,noexec,nosuid,size=32m \
  --cap-drop ALL --security-opt=no-new-privileges \
  -p 127.0.0.1:10000:10000 creditdss-public:local
```

Открыть http://127.0.0.1:10000/; `/api/health` сообщает только о
публичной витрине. Не добавлять DB connection strings, админские
пароли или application signing keys в deployment этого образа.

В текущем облачном окружении Docker CLI отсутствовал: реальный
Uvicorn с точно скопированным whitelist и минимальным окружением
прошёл smoke-тест (сервер, HTTP и заголовки, точное совпадение
HTML/PNG, запрет операционных запросов/мутаций, 429, отсутствие
чувствительных импортов/файлов). Регрессии существующего полного
режима витрины: 4/4 теста прошли. Фактический OCI build ещё не был
выполнен; отдельная CI job собирает образ и проверяет его внутри
контейнера без внешней сети, с read-only root. Никаких изменений или
переключения live Render в этом исследовании не сделано.
