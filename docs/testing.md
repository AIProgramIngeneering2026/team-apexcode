# Стратегия тестирования

## Пирамида и фактическое распределение

Числа получены через `pytest --no-cov --collect-only -q` по указанным каталогам и файлам; параметризованные кейсы считаются отдельными тестами. Всего **713 тестов** (практика 7 добавила 32 теста журнала в `tests/observability`, внешний разбор отказа `tests/external/test_incident_log.py` и тесты миграции 0002 и контракта хранилища).

| Уровень | Набор | Тестов | Доля |
|---|---|---:|---:|
| Unit | `tests/domain`, `tests/channels`, `tests/adapters`, `tests/test_worker.py`, `tests/test_architecture.py` | 395 | 55,4% |
| Integration | `tests/storage`, `tests/api`, `tests/integration`, `tests/test_core_integration.py` | 273 | 38,3% |
| E2E | `tests/test_e2e_api_sqlite.py` | 1 | 0,1% |
| External integration | `tests/external` | 12 | 1,7% |
| Observability | `tests/observability` | 32 | 4,5% |

Ориентир пирамиды: 60–70% unit, 25–35% integration, 1–5% E2E. Unit-доля (59,5%) почти достигает нижней границы. Integration-доля (33,7%) укладывается в ориентир, потому что значительная часть проверок приходится на контракт хранилища, который прогоняется на двух реализациях (память и SQLite), на HTTP API и на проверку миграций. Observability (4,8%) выделена отдельно: тесты журнала собирают приложение целиком (API, воркер, репозиторий) и читают реальный JSON-вывод. External integration (1,8%) выделена отдельно, чтобы отличать HTTP-интеграцию с управляемым получателем от E2E-теста API/SQLite. E2E-доля ниже ориентира: сквозной путь один, а остальные пути проверены интеграционными тестами на реальной SQLite. Не сокращаем полезные проверки ради формального процента. `test_villains.py::test_no_chain_of_commands_breaks_the_core` — один тест, перебирающий 78 125 цепочек команд.

## Что проверяется и что изолируется

| Уровень | Объект проверки | Подменено / изолировано |
|---|---|---|
| Unit | Доменные переходы, Dispatcher, каналы, Worker, границы архитектуры | `FakeSender` вместо сети; `FakeChannel`/`FakeRegistry` как stub/fake канала; `BlockingChannel` для управления потоками воркера; `Delegating`-обёртки как spy/stub репозитория; `caplog` как spy логов; `monkeypatch` подменяет часы в `Notification` |
| Integration | Контракт репозитория (память и SQLite), миграции, гонки, HTTP API, wiring приложения | В API unit-набора применяется `InMemoryNotificationRepository`; `monkeypatch` на `repo.get`/`repo.ping` — stub ошибок. В `tests/integration` репозиторий не подменяется: реальная SQLite создаётся миграциями в `tmp_path`; канал использует `FakeSender`, чтобы не обращаться в сеть |
| E2E | Полный путь API → SQLite → Worker → попытки доставки и повтор запроса | Реальная SQLite и миграции; `FakeSender` изолирует внешний HTTP-приёмник |
| External integration | API → SQLite → Worker → `HttpxSender` → HTTP fake → SQLite result; разбор отказа по журналу | Только получатель локальный fake; HTTP-клиент и SQLite реальные |
| Observability | События Job, связь `correlation_id` и `job_id`, отсутствие секретов в журнале | Репозиторий в памяти (и SQLite для сквозной связи через БД), `FakeSender`; журнал снимается настоящим `configure_logging` в память (`logs` в `tests/conftest.py`) |

## Критичные сценарии и регрессионные тесты

- Создание → воркер → `delivered` с успешной попыткой: `tests/test_e2e_api_sqlite.py::test_create_wait_delivered_get_attempts_and_repeat_does_not_resend`, `tests/integration/test_api_sqlite.py::test_create_worker_and_get_persists_success`.
- Идемпотентность: повтор, конфликт тела, параллельные запросы: `tests/api/test_idempotency.py`, `tests/api/test_violations.py::test_n47_parallel_double_click_creates_one_notification`, `tests/integration/test_api_sqlite.py::test_idempotency_replay_conflict_and_replay_after_delivery` и `test_parallel_idempotent_requests_create_one_row`.
- Переходы Job: все пары и перебор цепочек — `tests/domain/test_notification.py`, `tests/domain/test_villains.py`.
- Отмена против захвата воркером: `tests/storage/test_concurrency.py::test_cancel_and_claim_race_applies_exactly_one`.
- Атомарность `finish`: `tests/storage/test_violations_storage.py::test_n46_delivered_always_has_successful_attempt`, `tests/storage/test_durability.py::test_finish_writes_status_and_attempts_together`.
- Повторный `run_once`/`finish` не отправляет и не записывает второй раз: `tests/storage/test_violations_storage.py::test_n48_worker_run_once_twice_calls_channel_once`, `test_n48_second_finish_returns_false_and_keeps_attempts`, `tests/test_worker.py::test_run_once_called_twice_calls_channel_only_once`.
- Единый формат ошибок и статусы: `tests/api/test_errors.py`, `tests/integration/test_api_sqlite.py::test_api_errors_have_unified_shape_and_do_not_persist`.
- Сбой Tool и пропавший канал не останавливают воркер: `tests/domain/test_dispatcher.py`, `tests/test_worker.py::test_run_once_when_channel_raises_fails_with_internal_error_and_processes_next`, `test_run_once_when_channel_not_registered_fails_with_internal_error`.
- Сбой самого Dispatcher и остановка воркера не приводят к потере или двойной отправке: `tests/test_worker.py::test_run_once_when_dispatcher_raises_leaves_notification_sending_and_logs_error`, `test_stop_while_send_is_in_progress_waits_for_it_to_finish`, `test_run_once_when_all_slots_are_busy_does_not_start_another_send`.
- Классификация ответов получателя, включая коды вне `200–599`: `tests/channels/test_http_sender.py::test_fake_sender_classifies_status_code_boundaries_as_documented`, `tests/channels/test_webhook_channel.py`.
- Данные переживают перезапуск: `tests/storage/test_durability.py::test_notification_and_attempts_survive_restart`.
- События Job и связь запросов: `tests/observability/test_job_events.py`, `tests/observability/test_correlation.py`; секреты не попадают в журнал (адрес, сообщение, путь, текст исключения, логи httpx): `tests/observability/test_no_secrets.py`; разбор отказа: `tests/external/test_incident_log.py`.
- Секрет из `recipient` не попадает в ошибки и логи: `tests/api/test_violations.py::test_hidden_token_in_recipient_is_not_echoed_in_errors_or_logs`.

## Покрытие

`pytest-cov` запускает coverage.py с измерением ветвей. Команда `pytest` включает покрытие и проверяет порог **94%** (`fail_under` в `pyproject.toml`). Последний полный замер: **97,34%** общего покрытия (строки + ветви). Порог выбран с запасом около 3,4 п.п. от фактического результата; он не занижен ниже минимальных 85%.

Критичные модули в последнем отчёте: `domain/channel.py`, `domain/dispatcher.py`, `channels/registry.py`, `channels/log.py`, `channels/webhook.py`, `api/idempotency.py` и `storage/memory.py` — 100%; `domain/notification.py` — 99%; `channels/http_sender.py` — 99%; `adapters/httpx_sender.py` — 91%; `api/routes.py` — 97%; `worker.py` — 97%; `api/middleware.py` — 92%; `storage/sql.py` — 91%; `api/errors.py` — 90%.

Непокрытые участки — защитные ветви нештатного ввода и ошибок (обработчики редких HTTP-кодов в `api/errors.py`, отдельные ветви `middleware.py`, редкие ошибки SQL и цикла воркера). Основные переходы состояния, транзакционные гарантии и ошибки API покрыты сценарными тестами. Подробный список непокрытых строк показывает `pytest --cov-report=term-missing`.

## Соглашения и запуск

Имена: `test_<что>_<условия>_<результат>`; структура AAA (Arrange, Act, Assert); общие фикстуры — `repo`, `client`, `tmp_path`. Тесты детерминированы: без сети, реального времени в проверках и общего изменяемого состояния; независимы от порядка запуска. Единственные ожидания по времени — опрос `wait_until` в тестах фонового цикла воркера (`start`/`stop`) и короткое ожидание 0,2 с в тесте остановки воркера; потоки синхронизируются событиями. Исключение из соглашения об именах: `test_villains.py` и `test_violations*.py` сохраняют имена из отчётов практик 3–4.

```bash
pytest                              # весь набор с покрытием и проверкой порога
pytest tests/integration --no-cov   # любой частичный запуск — только с --no-cov
pytest --cov-report=html            # htmlcov/index.html
ruff check .
```

Любой запуск части тестов без `--no-cov` завершится ошибкой порога покрытия, потому что порог применяется к общему набору.

E2E-тест рекомендован заданием и реализован в `tests/test_e2e_api_sqlite.py`. Анализ предложений ИИ: [testing-ai.md](testing-ai.md).
