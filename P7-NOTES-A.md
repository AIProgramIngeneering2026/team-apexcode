# Участник 1: заметки к PR практики 7 (не коммитится в репозиторий)

Архив накладывается на `main` поверх текущего состояния. Файлы со старыми именами не удаляются.

## Как проверить

```bash
pip install -e ".[dev,storage,api,adapters]"
pytest                      # 664 теста, покрытие 97,45 % (порог 94 %)
ruff check .
pytest tests/external/test_incident_log.py --no-cov -s     # безопасный фрагмент журнала (7.6)
NOTIFY_DATABASE_URL=sqlite:///notify.db alembic upgrade head && alembic downgrade base
```

## Предлагаемое разбиение на PR (≤ ~300 строк, влить в этом порядке)

1. `feature/<N>-request-correlation-id`: `domain/notification.py`, `storage/sql.py`, `storage/memory.py`, `migrations/versions/0002_*`, `tests/storage/test_migrations.py`, `tests/storage/test_repository_contract.py`. **Влить первым:** от миграции 0002 зависит Участник 2 (перенос данных в PostgreSQL).
2. `feature/<N>-json-logging`: `src/notify/observability/*`, `api/middleware.py`, `api/errors.py`, `main.py`, `tests/conftest.py`, `tests/observability/test_jsonlog.py`, правила в `tests/test_architecture.py`.
3. `feature/<N>-job-events`: `api/routes.py`, `worker.py`, `domain/dispatcher.py`, `channels/log.py`, `tests/observability/{conftest,test_job_events,test_correlation,test_no_secrets}.py`, обновлённые `tests/channels/test_log_channel.py`, `tests/domain/test_dispatcher.py`, `tests/test_core_integration.py`, `tests/test_worker.py`.
4. `docs/<N>-incident-analysis`: `tests/external/test_incident_log.py`, `docs/{observability,incident-analysis}.md`, `docs/adr/0006-*`, правки `requirements.md`, `tool-contract.md`, `state-machine.md`, `architecture.md`, `adr/0003-*`, `testing.md`.

## Что важно знать Участнику 2

- **Миграция 0002** добавляет `notifications.request_correlation_id VARCHAR(128) NULL`. Скрипт переноса SQLite → PostgreSQL должен копировать колонки по интроспекции, чтобы колонка не потерялась. Миграция написана через `op.batch_alter_table` и выполнима на PostgreSQL (на нём это обычный `ALTER TABLE`).
- **`main.py`:** добавлен только вызов `configure_logging()` в начале `create()`. Участник 2 меняет строку создания engine: конфликта быть не должно (разные строки), но нужен `rebase`.
- **Запуск uvicorn:** отдельный `--no-access-log` не нужен, `configure_logging` сам отключает access-лог uvicorn и направляет его сообщения в JSON-поток. Переменные `LOG_LEVEL` (INFO) и `LOG_FORMAT` (json|text) нужно добавить в `.env.example` и `docker-compose.yml` (файлы Участника 2); неверное значение останавливает запуск.
- **`/health`:** не менял; события `http.request.completed` пишутся и для него (`path="/health"`, при переходе на `/health/live` и `/health/ready` шаблон подхватится сам).
- **`LogChannel`** больше не пишет текст сообщения, это требование задания; для демонстрации в Compose использовать `fake-webhook`.
- В `docs/architecture.md` я добавил только ссылки и строки о журнале; схемы (три контейнера, PostgreSQL) правит Участник 2.
- README не менялся: ссылку на `docs/observability.md` добавит Участник 2.

## Абзацы для отчёта `p7.md`

### 7.1 События Job
Журнал пишет JSON, одна запись на строку (`src/notify/observability/`). События `job.accepted`, `job.started`, `job.finished` (исход `delivered` или `failed` с `error_code`), `job.cancelled`, `job.finish_lost`; в каждом есть `ts`, `level`, `job_id`, `operation`, `outcome`, а в `job.finished` при отказе ещё `error_code`, число попыток и длительность. Предусмотренный отказ получателя пишется как `job.finished` с уровнем WARNING. Проверка: `tests/observability/test_job_events.py` (успех, `503`, `404`, отмена, повтор, падение канала). Список событий и полей: `docs/observability.md`.

### 7.2 Связь событий
Middleware назначает каждому HTTP-запросу `correlation_id` (из `X-Correlation-ID` или сгенерированный) и пишет `http.request.completed`. ID запроса создания сохраняется в БД (`notifications.request_correlation_id`, миграция 0002), воркер берёт его из записи и ставит в события и в `X-Correlation-ID` вебхука; события воркера несут `request_correlation_id` и `job_id`. Запрос `GET /notifications/{id}` имеет свой ID, а его запись содержит тот же `job_id`. Проверка: `tests/observability/test_correlation.py`, в том числе через «перезапуск» на SQLite. Секреты: `tests/observability/test_no_secrets.py` подставляет искусственный секрет в адрес, сообщение, путь и текст исключения и проверяет его отсутствие во всех строках журнала (в том числе в логах httpx); мутационная проверка показала, что тест ловит утечку.

### 7.6 Разбор по журналу
Сценарий: получатель отвечает дольше таймаута. Воспроизведение: `pytest tests/external/test_incident_log.py --no-cov -s`. Фрагмент журнала, подтверждённые факты, гипотезы и пределы журнала: `docs/incident-analysis.md`. Ключевой вывод: журнал Notify подтверждает `failed/timeout` после трёх попыток, но не доказывает, что получатель не обработал сообщение; тест показывает, что `FakeReceiver` принял сообщение и отсёк два дубля.

## ИИ
Если использовали: приложите промпты и результаты проверки (прогон `pytest`, мутационная проверка теста секретов).
