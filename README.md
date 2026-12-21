# team-remaster - конвейер обработки документов

Сервис принимает документы (PDF, DOCX, TXT) и задания на их обработку: извлечение текста,
подсчёт статистики, конвертацию формата и перевод. Каждое задание проходит жизненный цикл,
а результат и история сохраняются.

## Какую проблему решает

Обработку документов часто делают вручную: открыть файл, скопировать текст, посчитать
объём, перевести, сохранить в другом формате. Для десятков файлов это долго и с ошибками.
Сервис даёт единый API: загрузил документ, поставил задание, получил результат и статус.

## Для кого

- Студенты и преподаватели, которым нужно пакетно обработать материалы.
- Разработчики других сервисов, которым нужна обработка документов через API без своей реализации.

## Что входит в систему

- Загрузка документов: форматы PDF, DOCX, TXT, размер до 20 МБ; остальные отклоняются.
- Задания на обработку (Job) с жизненным циклом и отменой — состояния и переходы см. в [docs/requirements.md](docs/requirements.md#жизненный-цикл-job)
- Процессоры за единым контрактом: извлечение текста, статистика, конвертация формата, перевод.
- Внешний сервис перевода (LibreTranslate) через адаптер с timeout и retry.
- REST API с контрактом OpenAPI, идемпотентное создание заданий.
- Хранение метаданных, заданий и истории в БД с миграциями.

## Что не входит

- Пользовательский интерфейс (работа через API и Swagger UI).
- Регистрация и авторизация пользователей.
- Распознавание сканов (OCR).
- Деплой в облако.

## Стек

Python 3.14, FastAPI, PostgreSQL (psycopg) и SQLite для прежних данных и тестов, pytest, Docker Compose, GitHub Actions.

## Команда

- Васинович С. В.
- Копытов Е. А.

## Документация

- [Требования и сценарии](docs/requirements.md)
- [Как мы работаем](CONTRIBUTING.md)

## Быстрый запуск через Docker Compose

Нужен Docker с плагином Compose. Из чистого клона без `.env` и без токенов одна команда собирает
приложение и запускает PostgreSQL:

```bash
docker compose up --build -d --wait
```

Compose поднимает `db` (PostgreSQL 17) и `app` (FastAPI/uvicorn на `http://127.0.0.1:8000`).
Значения по умолчанию в `compose.yaml` предназначены только для локального демо и не являются
секретами; для другого окружения переопределите переменные из `.env.example` (файл `.env` не
попадает в Git). Приложение применяет миграции PostgreSQL при старте.

Проверка готовности:

```bash
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
```

Ожидаемые ответы — HTTP 200 `{"status":"alive"}` и HTTP 200 `{"status":"ready"}`.
Swagger UI: `http://127.0.0.1:8000/docs`.

Тесты и покрытие в собранном контейнере (PostgreSQL-тесты используют отдельные временные схемы):

```bash
docker compose exec app python -m pytest
docker compose exec app sh -c 'python -m coverage run -m pytest && python -m coverage report'
```

Остановка:

```bash
docker compose down
```

Удалить также тома с данными БД и документов: `docker compose down -v`.

Правила проверок состояния:

- `GET /health/live` — liveness. Возвращает HTTP 200 `{"status":"alive"}`, пока процесс приложения
  отвечает по HTTP; база данных не проверяется, поэтому временная недоступность БД не влияет на ответ.
- `GET /health/ready` — readiness. Возвращает HTTP 200 `{"status":"ready"}`, только если обязательная
  БД доступна и схема применена. Если БД недоступна, возвращает HTTP 503 `{"status":"not_ready"}`;
  после восстановления БД следующий запрос снова даёт 200 без перезапуска приложения.

## Локальная разработка

Требуется Python 3.14. Установите проект и зависимости для разработки:

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Запуск тестов:

```bash
python -m pytest
```

Тесты PostgreSQL включаются переменной `TEST_DATABASE_URL` и создают для каждого теста отдельную
временную схему, не затрагивая таблицы `public`. Если переменная не задана, эти тесты пропускаются.
Например, с поднятой через Compose БД:

```powershell
docker compose up -d db
$env:TEST_DATABASE_URL = "postgresql://remaster:remaster_dev@localhost:5433/remaster"
python -m pytest
```

Проверка покрытия с учётом ветвлений:

```bash
python -m coverage run -m pytest
python -m coverage report
```

CI выполняет обе команды для каждого pull request с сервисом PostgreSQL. Порог покрытия — 80%.
Переменные локальной среды перечислены в `.env.example`; файл `.env` с локальными значениями не попадает в Git.

### HTTP API

После установки зависимостей запустите сервис одной командой:

```bash
python -m uvicorn remaster.api:app --workers 1 --no-access-log
```

Хранилище выбирается переменной `DATABASE_URL`: `postgresql://...` — PostgreSQL, `sqlite:///путь` —
прежняя файловая SQLite. Если `DATABASE_URL` не задана, используется SQLite в `.remaster-data/jobs.sqlite`.
Swagger UI доступен на `http://127.0.0.1:8000/docs`. Контракт хранится в
[`docs/api/openapi.yaml`](docs/api/openapi.yaml) и проверяется тестом.
Сервис рассчитан на один процесс и доверенную среду. Данные по умолчанию
лежат в `.remaster-data/`. Переменная `REMASTER_DATA_DIR` переопределяет
этот путь. При старте сервис применяет миграции к базе; если PostgreSQL временно недоступен,
приложение продолжает отвечать на liveness, а readiness возвращает 503 до восстановления БД.
Проверки состояния описаны в разделе «Быстрый запуск через Docker Compose».

Загрузите PDF, DOCX или TXT через `POST /documents`, затем передайте
`document_id`, операцию `extract_text`, `stats` или `translate` и заголовок
`Idempotency-Key` в `POST /jobs`. Результат возвращается в поле `result`
маршрута `GET /jobs/{id}`. Конвертация и файловые результаты
в текущей версии недоступны.

После перезапуска задания в `uploaded` и `queued` подхватываются снова,
а прерванные задания в `processing` переходят в `failed` с кодом
`interrupted`. Готовые результаты остаются доступны.

Для `translate` укажите `params.target_lang` (например, `fr`) и при необходимости
`params.source_lang`. Без языка источника сервис передаёт LibreTranslate значение
`auto`. Адрес LibreTranslate берётся из `TRANSLATION_BASE_URL`, по умолчанию
`http://localhost:5000`. Успешный ответ поставщика — HTTP 200, `application/json`
и непустая строка `translatedText`. Неподходящий ответ завершает Job ошибкой.

На попытку отводится до 5 секунд, на всю операцию перевода — до 12 секунд и
не более трёх попыток. Повторяем временные ошибки связи и HTTP 502, 503, 504.
Ответы 4xx и нарушения контракта завершают обработку сразу. Повтор безопасен
для этой операции, поскольку запрос переводит текст без создания ресурса.

Проверки перевода запускаются через управляемый fake в процессе тестов.
Доступ к LibreTranslate и учётные данные для этого не нужны.

```bash
python -m pytest tests/test_translation_contract.py
```

Обычный прогон CI также включает эти тесты.

### Журнал событий и correlation ID

Приложение пишет структурированный журнал в `stdout`: одна JSON-строка на событие, уровень задаётся
`LOG_LEVEL` (по умолчанию `INFO`). Основные события: `job.started` и `job.finished` — начало и
завершение Job (поля `time`, `level`, `event`, `correlation_id`, `job_id`, `operation`, `outcome`;
у неуспешного завершения есть `error_code`); `job.created` и `job.status` — создание Job и запрос
её состояния; `http.request` — один запрос (`correlation_id`, `method`, `path`, `status_code`,
`duration_ms`, для маршрутов Job также `job_id`); `request.failed` — необработанная ошибка (только
`error_type`, `correlation_id` и путь, без текста исключения и трассировки).

Каждому HTTP-запросу назначается новый `correlation_id` (UUID); он возвращается в заголовке
ответа `X-Correlation-ID`. Фоновая обработка, запущенная запросом `POST /jobs`, получает
`correlation_id` этого запроса: события `job.started` и `job.finished` содержат его вместе с
`job_id`. Последующий `GET /jobs/{id}` получает собственный `correlation_id`, а его записи
(`job.status`, `http.request`) содержат тот же `job_id`. Так запросы различимы, а события одной
Job связываются по `job_id` и `correlation_id` запроса создания.

В журнал не записываются секреты, заголовки, тела запросов, имена файлов и содержимое документов;
тесты с искусственным секретом проверяют его отсутствие в событиях, включая случай исключения.

Воспроизведение отказа внешней зависимости (fake-сервис перевода отвечает дольше timeout,
существующие timeout/retry из практики 6 не менялись):

```bash
python -m pytest tests/test_failure_events.py -q -s
python scripts/reproduce_translation_failure.py
```

В контейнере из Compose: `docker compose exec app python scripts/reproduce_translation_failure.py`.

Обе команды завершают Job со статусом `failed` и `error.code = "translation_unavailable"` и
печатают безопасный фрагмент событий одного запроса. Timeout в журнале подтверждает только
исход на стороне сервиса; он не доказывает, что внешний сервис не получил запрос и не выполнил
перевод. Для проверки этой гипотезы нужны журналы/метрики внешнего сервиса, идентификаторы
запросов на его стороне или сетевой дамп.

### Хранилище заданий

Основное серверное хранилище — PostgreSQL (`PostgresJobStore`). `DATABASE_URL` вида
`postgresql://...` включает его в приложении; схема создаётся и изменяется пронумерованными
SQL-миграциями из `src/remaster/storage/migrations_postgres/`, применённая версия хранится в
таблице `schema_migrations`. Повторный запуск миграций безопасен. В Docker Compose PostgreSQL
используется по умолчанию.

Прежняя файловая база SQLite (`SQLiteJobStore`) сохранена для локального режима без сервера БД,
тестов и переноса старых данных. Перед использованием файловой базы напрямую вызовите
`SQLiteJobStore(path).migrate()`: команда применяет пронумерованные SQL-миграции и хранит версию
схемы в `PRAGMA user_version`.

Перенос Job и ключей идемпотентности из SQLite в PostgreSQL:

```bash
python -m remaster.storage.transfer \
  --sqlite .remaster-data/jobs.sqlite \
  --target postgresql://remaster:remaster_dev@localhost:5433/remaster
```

Команда применяет миграции PostgreSQL и выполняет upsert записей `jobs` и `idempotency_keys`
(сохраняя id, статус, результат, ошибку, ревизию и время). Параметр `--job-id <id>` переносит
только одну Job вместе с её ключами. Файлы документов в БД не входят, но результат уже
обработанной Job хранится в строке БД и доступен через `GET /jobs/{id}`. Вывод команды — JSON
со сводкой переноса.

Передайте хранилище обработчикам через интерфейс `JobStore`; в модульных тестах можно передать
`MemoryJobStore`.

После проверки запроса передайте в `create` ключ, полный JSON-объект запроса
и валидированные поля Job. `created` показывает, нужно ли запускать
фоновую обработку. Повтор возвращает Job в текущем состоянии.
`IdempotencyConflict.job_id` содержит идентификатор исходного Job.

Для смены состояния загрузите запись через `get`, вызовите нужный метод
`record.job` и передайте запись в `save`. Для следующего перехода используйте
возвращённую запись с новой ревизией. При `ConcurrentJobUpdate` перечитайте
Job и проверьте, допустим ли переход из его текущего состояния.

## Практика 8. Советник перевода

Из корня чистого клона с Docker Compose выполните команды ниже. В демонстрации
FastAPI TestClient запускает приложение с MockAdvisor и заглушкой перевода.
Реальный провайдер и ключи не нужны. Проверки PostgreSQL используют отдельные
временные схемы внутри контейнера db.

```sh
docker compose up --build -d --wait
docker compose exec app python -m pytest -v -s tests/test_proposals.py tests/test_observability.py::test_proposal_correlation_and_denial
docker compose exec app sh -c 'TEST_DATABASE_URL="$DATABASE_URL" python -m pytest -v tests/test_postgres_storage.py'
docker compose down
```

В выводе теста журнала найдите proposal.denied с reason=invalid_advice,
затем proposal.ready и proposal.decision. У последних двух одинаковые job_id
и proposal_id, разные correlation_id. В журнал не попадают текст перевода
и комментарий оператора. В тесте обновления сначала читаем Job на схеме 001,
затем запускаем приложение с миграцией 002 и сравниваем GET после перезапуска.

Для завершённой Job translate выполните POST /jobs/{id}/proposal без тела.
GET по тому же адресу читает сохранённый совет. Передайте id предложения
в POST /proposals/{id}/decision с JSON
`{"choice":"accepted","comment":"Проверю перевод"}`.
Повтор возвращает исходное время. Изменение комментария или выбора даёт 409.
Принятие совета не запускает перевод. [Примеры и ошибки](docs/advisor.md).
