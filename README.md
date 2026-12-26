# Notify — сервис уведомлений

Небольшой HTTP-сервис, который принимает запросы «отправь сообщение получателю через канал X», выполняет отправку в фоне и хранит статус и историю попыток по каждому уведомлению.

> Учебный командный проект курса «Программная инженерия». Команда: <!-- TODO: название команды латиницей, ФИО участников -->

## Какую проблему решает

Сервисам и скриптам, которым нужно кого-то уведомить (отправить webhook, сообщение в Telegram, запись в лог), приходится каждый раз писать свой код отправки, обработки таймаутов и повторов, и нигде не видно, дошло ли сообщение.

Notify даёт единый API:

- один запрос вместо отдельной интеграции с каждым каналом;
- понятный статус каждого уведомления: принято, отправляется, доставлено, не доставлено, отменено;
- безопасный повтор запроса (идемпотентность): если клиент не получил ответ и отправил запрос заново, сообщение не уйдёт дважды;
- история попыток доставки с причиной ошибки.

## Для кого

| Пользователь | Что ему нужно |
|---|---|
| Разработчик, интегрирующий свой сервис с Notify (основной клиент API) | Создать уведомление, узнать его статус, отменить, пока оно не отправлено |
| Получатель webhook (внешняя система) | Получить HTTP POST с сообщением и идентификатором уведомления |
| Дежурный/разработчик, разбирающий проблемы | По логам с `correlation_id` и истории попыток понять, почему уведомление не доставлено |

## Что входит в систему

- REST API с OpenAPI-контрактом: создание уведомления (с ключом идемпотентности), получение по id, список с фильтром по статусу, отмена, список каналов, health check.
- Жизненный цикл уведомления с проверкой переходов: `accepted → sending → delivered / failed`, `accepted → cancelled`.
- Каналы за единым контрактом: `log` (запись в лог), `webhook` (HTTP POST), `telegram` (по возможности).
- Адаптер внешних HTTP-вызовов: timeout, ограниченное число повторов, обработка недоступности и некорректного ответа.
- Фоновая обработка: воркер берёт принятые уведомления и отправляет их; зависшие в `sending` переводятся в `failed` с причиной `interrupted`.
- Хранилище с миграциями (SQLite на прототипе, затем PostgreSQL).
- Структурированные логи с correlation ID, конфигурация из окружения.
- Автотесты и CI, запуск одной командой `docker compose up`.

## Чего в системе нет (границы)

- Пользовательского интерфейса (только API).
- Регистрации пользователей, авторизации и разграничения прав (в первой версии доступ к API без аутентификации, см. [ADR-0003](docs/adr/0003-no-authentication.md)).
- Отправки email и SMS.
- Ручного повтора неудачного уведомления (`failed` — конечное состояние).
- Шаблонов сообщений, рассылок по спискам, приоритетов и очередей на брокере (Kafka, RabbitMQ).
- Гарантии «ровно один раз» на стороне получателя: сервис обеспечивает «хотя бы один раз» и передаёт `X-Notification-Id`, чтобы получатель мог отсекать дубли.
- Защиты от обращений на внутренние адреса (SSRF) — известное ограничение учебной версии.
- Использования LLM — это второй семестр (см. ниже).

## Как устроено

```
запрос → Notification (Job) → Dispatcher → Registry → Channel (Tool) → ToolResult
```

- `Notification` — единица работы с состояниями и проверкой переходов.
- `Dispatcher` — берёт уведомление, находит канал в `Registry`, вызывает его и по результату переводит уведомление в `delivered` или `failed`; конкретных каналов не знает.
- `Registry` — соответствие «имя канала → реализация».
- `Channel` — единый контракт отправки: `send(recipient, message) → ToolResult`.

Схемы контекста и компонентов — в [docs/architecture.md](docs/architecture.md), сценарии — в [docs/requirements.md](docs/requirements.md), жизненный цикл — в [docs/state-machine.md](docs/state-machine.md), контракт канала — в [docs/tool-contract.md](docs/tool-contract.md).

### Задел под LLM (второй семестр)

LLM будет принимать запрос на естественном языке («напомни Ивану в Telegram завтра про созвон»), выбирать канал из списка `GET /channels` и формулировать текст под получателя. Для этого выбор канала и составление сообщения вынесены за интерфейс, сейчас они задаются явно в запросе.

## Стек

Python 3.12, FastAPI, SQLAlchemy + Alembic, SQLite → PostgreSQL, httpx, pytest, GitHub Actions, Docker Compose.

## Запуск

Требуется Docker Compose v2. Для локального запуска из чистого клона:

```bash
cp .env.example .env
# При необходимости замените POSTGRES_PASSWORD в .env
docker compose up --build
```

Compose поднимает API, PostgreSQL 16 и `fake-webhook`; перед запуском API автоматически
выполняется `alembic upgrade head`. Проверки состояния:

```bash
curl -i localhost:8000/health/live
curl -i localhost:8000/health/ready
```

`/health/live` подтверждает, что процесс отвечает; `/health/ready` проверяет доступность БД.
Подробный сценарий отказа и восстановления описан в [docs/health.md](docs/health.md).
Для отправки webhook в Compose используйте URL получателя `http://fake-webhook:8080/ok`
(режимы `/slow`, `/error503`, `/bad` доступны для демонстрации ошибок).

Остановка без удаления данных: `docker compose down`. Для удаления PostgreSQL volume вместе
с данными: `docker compose down -v`.

Установка для локальной разработки и тестов:

```bash
pip install -e ".[dev,storage,api,adapters,postgres]"
pytest
ruff check .
pytest tests/advice tests/observability --no-cov
```

Тесты PostgreSQL включаются переменной окружения `NOTIFY_TEST_POSTGRES_URL` (URL тестовой БД);
без неё они пропускаются. Например:

```bash
NOTIFY_TEST_POSTGRES_URL=postgresql+psycopg://notify:password@localhost:5432/notify_test pytest tests/storage --no-cov
```

Документы: [архитектура](docs/architecture.md), [проверки здоровья](docs/health.md),
[наблюдаемость](docs/observability.md).

## Советы агента и решения оператора

Для завершённого уведомления (`delivered` или `failed`) Notify может запросить совет mock-агента. Агент предлагает следующий шаг дежурного, но **не меняет Job, не отправляет уведомление повторно и не вызывает каналы**. Решение `accepted` или `rejected` отдельно и явно записывает оператор через API. На одно уведомление сохраняется не более одного предложения; первое решение окончательно.

Операции API:

- `POST /notifications/{id}/advice` — запросить анализ (`201` новое предложение, `200` повтор);
- `GET /notifications/{id}/advice` — прочитать предложение и решение;
- `POST /advice/{advice_id}/decision` — записать решение оператора (`201` запись, `200` идемпотентный повтор).

По умолчанию используется локальный `MockAdvisor`; внешняя модель и API-ключи не нужны. `ADVISOR=mock` включает его, `ADVISOR=off` отключает маршруты советов. `ADVISOR_TIMEOUT_SECONDS` задаёт таймаут агента (по умолчанию 5 секунд). Агент получает только разрешённый контекст без `recipient` и `message`; ответ проверяется до сохранения.

### Демонстрация с mock-агентом

После `cp .env.example .env` и `docker compose up --build` выполните команды ниже. Для быстрого отказа используется fake-получатель `/error503`; для таймаута (около 17 секунд до `failed/timeout`) замените путь получателя на `/slow`.

```bash
# 1. Создать уведомление с быстрым отказом
curl -s -X POST localhost:8000/notifications \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-p8-1' \
  -d '{"channel":"webhook","recipient":"http://fake-webhook:8080/error503","message":"demo"}'
# 2. Сохранить id и дождаться failed через GET /notifications/<id>
# 3. Запросить совет
curl -s -i -X POST localhost:8000/notifications/<id>/advice -H 'X-Correlation-ID: req-analyze'
# 4. Принять совет
curl -s -i -X POST localhost:8000/advice/<advice_id>/decision \
  -H 'Content-Type: application/json' -H 'X-Correlation-ID: req-decide' \
  -d '{"decision":"accepted","comment":"Сверю с журналом провайдера"}'
# 5. Повторить тот же запрос: 200 и прежний decided_at
curl -s -i -X POST localhost:8000/advice/<advice_id>/decision \
  -H 'Content-Type: application/json' -H 'X-Correlation-ID: req-decide-retry' \
  -d '{"decision":"accepted","comment":"Сверю с журналом провайдера"}'
# 6. Перезапустить приложение и прочитать совет и исходный Job
docker compose restart app
curl -s localhost:8000/notifications/<id>/advice
curl -s localhost:8000/notifications/<id>
# 7. Найти записи журнала по Job
docker compose logs app | grep '"job_id": "<id>"'
```

Сравните шаг 2 и шаг 6: статус, причина и попытки Job не меняются после анализа и решения. Повторного вызова получателя нет.

## Миграции базы данных

Схему БД создают только миграции Alembic (`migrations/`); приложение таблиц при старте не создаёт.
URL берётся из переменной `NOTIFY_DATABASE_URL` (по умолчанию в `.env.example`: `sqlite:///notify.db`).

```bash
pip install -e ".[storage]"
export NOTIFY_DATABASE_URL=sqlite:///notify.db     # Windows (PowerShell): $env:NOTIFY_DATABASE_URL="sqlite:///notify.db"
alembic upgrade head      # применить все миграции к пустой или существующей БД
alembic downgrade base    # откатить
```

Настройки воркера (`.env.example`): `WORKER_POLL_INTERVAL_SECONDS` (по умолчанию 1) и
`WORKER_CONCURRENCY` (по умолчанию 4). Устройство хранилища и воркера: [ADR-0001](docs/adr/0001-background-worker.md),
[ADR-0004](docs/adr/0004-repository-port.md).

Настройки отправки webhook (`.env.example`; адаптер `src/notify/adapters/httpx_sender.py`):
`HTTP_ATTEMPT_TIMEOUT_SECONDS` (5 — ожидание одной попытки), `HTTP_MAX_ATTEMPTS` (3),
`HTTP_RETRY_PAUSE_SECONDS` (1) и `HTTP_TOTAL_DEADLINE_SECONDS` (17 — предел на всю отправку).
Получатель должен подтверждать приём: `200`, `Content-Type: application/json` и заголовок
`X-Notification-Id` с id из запроса ([ADR-0005](docs/adr/0005-webhook-receiver-contract.md)).

## Разработка и тесты

### Тесты внешней интеграции

```bash
pytest tests/external --no-cov
```

Тесты поднимают локальный fake HTTP-получатель на loopback и случайном свободном порту.
Внешняя сеть, реальные webhook-адреса и учётные данные не нужны. Полный `pytest` также
включает эти тесты; для частичного запуска используется `--no-cov`, поскольку порог
покрытия применяется ко всему набору.


Нужен Python 3.12+.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows (PowerShell): .venv\Scripts\Activate.ps1
pip install -e ".[dev,storage,api,adapters]"

pytest          # все тесты, branch coverage и порог из pyproject.toml
pytest --cov-report=html  # HTML-отчёт в htmlcov/
ruff check .    # линтер

```

Доменное ядро (`src/notify/domain`, `src/notify/channels`) не импортирует веб-фреймворк, БД и HTTP-клиент; это проверяет `tests/test_architecture.py`. Он же следит за направлением зависимостей между слоями: `api` не импортирует `storage`, `worker` и `adapters` (зависимости внедряются), `storage` не знает `api` и воркера, `adapters` (httpx) не знает `api`, `storage`, `worker`.

Подробнее об уровнях, критичных сценариях и соглашениях: [docs/testing.md](docs/testing.md).

## Документы проекта

- [docs/requirements.md](docs/requirements.md) — сценарии, критерии приёмки, жизненный цикл, раздел «Что предложил ИИ»
- [docs/architecture.md](docs/architecture.md) — схемы контекста и компонентов, ответственность компонентов
- [docs/state-machine.md](docs/state-machine.md) — состояния уведомления, разрешённые и запрещённые переходы
- [docs/api/openapi.yaml](docs/api/openapi.yaml) — контракт API (OpenAPI 3), единый формат ошибок
- [docs/tool-contract.md](docs/tool-contract.md) — контракт канала (`Channel`) и агента (`Advisor`), каналы `log` и `webhook`
- [docs/p8-plan.md](docs/p8-plan.md) — план практики 8
- [docs/adr/0008-advisor-proposals.md](docs/adr/0008-advisor-proposals.md) — предложения агента и решения оператора
- Решения (ADR):
  - [ADR-0001](docs/adr/0001-background-worker.md) — отправка фоновым воркером, очередь в БД;
  - [ADR-0002](docs/adr/0002-idempotency-key-storage.md) — ключ идемпотентности хранится в таблице уведомлений;
  - [ADR-0003](docs/adr/0003-no-authentication.md) — в первой версии API без аутентификации;
  - [ADR-0004](docs/adr/0004-repository-port.md) — порт хранилища `NotificationRepository`, синхронный, один метод — одна транзакция;
  - [ADR-0005](docs/adr/0005-webhook-receiver-contract.md) — контракт подтверждения webhook-получателя, таймауты и повторы;
  - [ADR-0006](docs/adr/0006-structured-logging-and-correlation.md) — структурированное логирование и correlation ID;
  - [ADR-0007](docs/adr/0007-postgresql-and-compose.md) — PostgreSQL и Docker Compose;
  - [ADR-0008](docs/adr/0008-advisor-proposals.md) — предложение агента и решение оператора
- [docs/contract-check.md](docs/contract-check.md) — проверка контракта колодой К1–К10, раздел «Что предложил ИИ»
- [docs/backlog.md](docs/backlog.md) — список задач (зеркало issues)
- [CONTRIBUTING.md](CONTRIBUTING.md) — правила веток, коммитов, review и Definition of Done

## Фото листа команды

<!-- TODO: добавить фото листа A3 (название, ФИО, тема, скелет, основной сценарий с карточками соседей) -->

![Лист команды](docs/img/team-sheet.jpg)
