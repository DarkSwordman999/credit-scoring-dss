# Изолированный ONNX-инференс и допуск исследовательской версии

## Причина разделения сред

В предыдущей сборке полного Python-стека обнаружены два advisory без зафиксированного исправления: [LightGBM CVE-2026-92786](https://github.com/advisories/GHSA-fhjh-xqqj-cjf5) и [Pillow CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9). Чтобы не снижать качество переобучением на другом алгоритме ради исправления зависимости, доверенные локальные модели экспортируются в ONNX офлайн. Инференс не загружает joblib/pickle. Никаких произвольных загрузок моделей через API.

```text
offline train (доверенная изолированная среда)
 -> export ONNX -> сравнение с исходной моделью на настоящем holdout
 -> SHA-256 всех графов + schema + calibration/reference metadata
 -> immutable ONNX registry -> research-only promote
 -> отдельный CPU ONNX runtime -> local HTTP API /ml
```

В inference-only окружении отсутствуют LightGBM, CatBoost, Pillow (PIL), joblib, sklearn и тренировочные конверторы. Проверено импортами и в чистом venv. ONNX Runtime 1.32.0, numpy 2.3.5, pandas 2.2.3, FastAPI 0.141.1. Полный Linux amd64 CPython 3.12 lock из 25 колёс (`requirements-portable-linux.lock`) с контрольными суммами. Установка `--require-hashes` и pip check прошли. pip-audit 27.12.2026: **известных уязвимостей в этом зафиксированном наборе не найдено**. Это факт проверки на конкретную дату, не гарантия абсолютной безопасности. [SBOM](results/portable_sbom.json), [аудит](results/portable_dependency_audit.json). Обучающая среда по-прежнему содержит отмеченные advisory; её прежний CI-audit остаётся блокирующим, без исключений. Не устанавливать requirements-export или requirements-service в inference-контейнер.

## Реестр графов и API

`ml.portable`: отдельный format=onnx-research-v1; допустимые имена файлов, SHA-256 и размер каждого графа, точная версия runtime и схема входов; активный и совместимый предыдущий граф. CPUExecutionProvider, ограничение числа потоков, размер графов, загрузка только проверенных bytes. Телеметрия ONNX Runtime отключается. JSON manifest содержит агрегированную калибровку/референсы; `/v1/model` не отдаёт полную spec. Нет десериализации pickle. При повреждении — совместимый предыдущий либо отказ и прежняя классическая система. Содержимое локального реестра должно быть доверенным и read-only для сервиса, SHA без внешней подписи не защищает от владельца, способного подменить и файл, и manifest. Никакого production promote.

На отдельном хостовом Linux venv:
```bash
python -m venv .venv-onnx
. .venv-onnx/bin/activate
pip install --require-hashes --only-binary=:all: -r requirements-portable-linux.lock
pip check
```

Выберите утверждённый локальный portable registry из архива, укажите ML_REGISTRY, ML_RESEARCH_KEY_FILE (файл секрета вне Git), запустите `uvicorn ml.portable_serve:app --factory --host 127.0.0.1 --port PORT --workers 1 --no-access-log --no-proxy-headers`. Main остаётся в собственном venv; из предыдущей реализации `ml.proxy_overlay:app` и ML_UPSTREAM направить на локальный порт ONNX. /ml/ (research UI), /api/ml/v1/predict, /api/ml/v1/model, /api/ml/v1/monitor, /api/ml/health/ready, /api/ml/metrics. Отличий в API для пользователя почти нет; модели имеют новую версию. Требуются прежние guard/auth, ограничения нагрузки, секрет, неизменяемость реестра. Доверенный сервис только loopback, не публиковать в интернет.

Контейнер `deploy-ml/Dockerfile.portable` использует тот же официальный закреплённый base image, непривилегированного пользователя, только нужные файлы inference, без training libs, модельного joblib и исходных наборов. `deploy-ml/compose-portable.yaml`: loopback, read-only registry/rootfs, no-new-privileges, секрет-файл, лимиты. Запуск после установки путей ML_REGISTRY_HOST и ML_SECRET_FILE в приватном env-файле:
```bash
docker compose --env-file deploy-ml/.env -f deploy-ml/compose-portable.yaml config
docker compose --env-file deploy-ml/.env -f deploy-ml/compose-portable.yaml build
docker compose --env-file deploy-ml/.env -f deploy-ml/compose-portable.yaml up -d
```

Отдельный CI `.github/workflows/portable-ci.yml`: хешированный lock, проверка импорта без пяти training packages, runtime/portable tests, pip-audit без исключений, сборка контейнера (без публикации образа). Real-data parity и HTTP-тесты проведены в локальном чистом venv на авторизованных публичных наборах; сырые данные и модели в CI не передаются. Старый training CI не удалён, его audit должен продолжать блокировать старое небезопасное окружение. В момент создания нового workflow Docker-движка в исследовательской среде нет; запуск проверен реальным Uvicorn в том же хешированном наборе зависимостей.

Проверка/откат на хосте:
```bash
python -m ml.portable --root artifacts/<portable-registry> status
python -m ml.portable --root artifacts/<portable-registry> rollback
python -m ml.portable --root artifacts/<portable-registry> promote --version <version> --research
python -m ml.release_gate --root artifacts/<portable-registry> --audit-report docs/results/portable_dependency_audit.json
```
Для research моделей gate всё ещё возвращает код 2: бизнес-валидация, target, acceptance и данные обязательны. Аудит portable lock не добавляет прежних двух advisory в список блокеров. Допуск в действующее бизнес-приложение не дан.

## Новый независимый ODS эксперимент и перенос моделей

Новый остаток id % 10 == 2 не пересекается ни с первым id % 10 == 0, ни с двумя предыдущими id % 20 == 1/3. 300 000 настоящих заявок, 2 614 989 кредитных продуктов; 1153 признака, 1146 непостоянных в train, дополнительные распределения признаков трёх последних по rn кредитов. rn — порядок открытия, закодированные категории нельзя интерпретировать как величины. Потоковая подготовка `--spool` пишет агрегаты по одной партиции Parquet и собирает итог через ParquetWriter, без объединения всего широкого набора в памяти; результат 300 000/1153, проверены уникальность и остаток ID. Временная настройка 2 ordered-ID окна (границы 1,5/1,8 и 1,8/2,25 млн), финальный train 225 000, калибровка 30 000, новый test 45 000 (1 464 события). Средний val Logloss: LGBM15 0,149316; LGBM31 0,149140; LGBM63 0,150159; XGBoost depth5 0,149052 — выбран заранее по validation, runner-up LGBM31.

| Модель | AUC теста | Logloss | Brier | PR-AUC |
|---|---:|---:|---:|---:|
| Предыдущий замороженный LightGBM (823 признака), тот же holdout | 0,72963 | 0,13262 | 0,03068 | 0,08862 |
| Новый LightGBM 31 | 0,73923 | 0,13127 | 0,03051 | 0,09534 |
| Новый XGBoost depth5 | **0,74038** | **0,13111** | **0,03050** | **0,09552** |

Парный 95% стратифицированный bootstrap прироста AUC против предыдущей фиксированной модели [+0,00538; +0,01608]. Это совместный эффект нового размера выборки, признаков и параметров; не доказывает вклад каждого в отдельности. При отборе 50% наблюдаемых заявок 263 известных дефолта против 273 у прежней модели; при 70% 549 против 548, т.е. бизнес-преимущество не универсально. Не политика одобрения и не измеренные кредитные потери. Исходная метка по-прежнему не подтверждена как 90+/12м, AUC ниже порога 0,75. [Полный отчёт](results/large_bki_benchmark.json).

ONNX parity, все фактические test-строки: прежняя расширенная модель (22 500) максимальная разница откалиброванной вероятности 3,23e-7, AUC 0,73636022 → 0,73636045. Новый XGBoost (45 000) максимальная разница 4,97e-7, AUC 0,74037646 → 0,74037643; резерв LightGBM max 3,25e-7. Все проверки прошли заданный порог 2e-5 по вероятности и 1e-4 по AUC. [Активный новый граф](results/bki-large-xgb-onnx-v1.json), [предыдущий совместимый](results/bki-large-lgb-onnx-v1.json). Успешная ONNX parity на старой и новой схемах не меняет модельную пригодность.

Офлайн воспроизведение нового эксперимента (исходник ODS из ML_LIFECYCLE.md):
```bash
python -m ml.bki_data --archive data/ods.zip --work-dir work/ods --output work/bki-large.parquet --step 10 --remainder 2 --extended --recent --spool work/bki-shards
python -m ml.large_bki --parquet work/bki-large.parquet --source data/ods.zip --output artifacts/bki-large --registry artifacts/registry-bki-large --prior artifacts/bki-extended-tuned/model.joblib
python -m pip install -r requirements-export.txt
python -m ml.export_portable --active artifacts/bki-large/xgb5_350/model.joblib --fallback artifacts/bki-large/lgb31_500/model.joblib --test work/bki-large.parquet --root artifacts/registry-onnx-bki-large --output artifacts/onnx-large-parity --version bki-large-xgb-onnx-v1 --previous-version bki-large-lgb-onnx-v1
```
Export только в доверенной офлайн-среде обучения; не в контейнере serving. Для фактического сервиса registry-onnx-bki-large, PORT 8011. Raw BKI endpoint принимает полную обезличенную **закодированную** историю, включая recent3-агрегаты на стороне сервиса; для объяснения применяется групповая перестановочная Shapley-атрибуция исходной вероятности без нативного SHAP. Не отображать attribution как причинную или нормативный отказ.

HTTP-тест предыдущей ONNX-модели: 40/40 пакетных запросов из 5 фактических заявок, concurrency=4, p95 100 мс, объяснение, auth и metrics. Новый ONNX XGB: 40/40, 5 заявок, p95 103 мс в чистой среде, [отчёт](results/portable_large_loadtest.json). Не SLA. В чистом ONNX-runtime 5 тестов прошли на обоих фактических артефактах; полный исследовательский комплект 28 passed, 2 skipped (неприменимый ODS raw для Bondora и проверка отсутствия training в полном окружении).

## Точная бизнес-метка и локальная выгрузка

Найденная локальная демонстрационная creditdss.db не годится как реальная практика: генератор demo.py искусственно задаёт дефолты; имеется 3822 займа, включая незрелые 12-месячные выдачи, поэтому не использована в обучении. Публичный [OpenIntro LendingClub](https://openintrostat.github.io/openintro/reference/loans_full_schema.html) содержит исторические признаки просрочки и текущий loan_status, не подтверждённое будущее событие 90+/12м. Ни ODS, ни Bondora не заменяют локальную разметку.

Подготовлен [пустой шаблон](templates/local_credit_schema.csv.example) и `ml.local_data` для получения реальной банковской выгрузки: псевдоним заявки, issued_at, features_observed_at ≤ issued_at, реальные значения признаков ПДН/кредитной истории, max_dpd_12m от владельца источника, outcome_observed_through ≥ issued_at + 12 месяцев, as_of. JSON provenance требует source, provenance_verified_by, synthetic=false, target_definition строго `90+ days past due within 12 months of issuance`. Владелец данных должен проверить происхождение, законное право доступа и измерение дневного максимума, а не только вписать поля. Никаких ФИО, паспортов и телефонов. Проверка отклоняет будущие признаки, неизвестные и незрелые исходы; исключает даже преждевременно положительные события, чтобы не получить цензурированную выборку. Команда `python -m ml.local_data --csv /private/actual.csv --metadata /private/source.json --output work/local-bank`. Затем до обучения определить временные окна с maturity gap и метрики, проверить достаточность наблюдений, не использовать результат автоматически для решения. Реальной выгрузки этого формата не предоставлено.

### Дополнительная проверка готовности локальных данных

Идентификаторы читаются как строки (ведущие нули сохраняются), пустые и неоднозначные ключи отклоняются. Обязательны положительная сумма и целочисленный срок; дата наблюдения исхода не может предшествовать выдаче. Для выбора модели, калибровки и финального теста `ml.local_data.split` требует разрыв зрелости 12 месяцев не только между обучением и валидацией, но и между окончанием валидации и началом калибровки, окончанием калибровки и началом теста. Это консервативная защита от использования ещё неизвестных исходов для выбора модели. Автоматическое принятие кредитных решений не включается. Проверки контракта не являются эмпирическим обучением или доказательством качества.
