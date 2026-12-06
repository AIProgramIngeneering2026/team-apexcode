# Стратегия тестирования

## Пирамида и фактическое распределение

Числа получены через `pytest --no-cov --collect-only -q` по указанным каталогам/файлам; учитываются параметризованные кейсы как отдельные тесты. Всего **464 теста**.

| Уровень | Набор | Тестов | Доля |
|---|---|---:|---:|
| Unit | `tests/domain`, `tests/channels`, `tests/test_worker.py`, `tests/test_architecture.py` | 251 | 54,1% |
| Integration | `tests/storage`, `tests/api`, `tests/integration`, `tests/test_core_integration.py` | 212 | 45,7% |
| E2E | `tests/test_e2e_api_sqlite.py` | 1 | 0,2% |

Текущее распределение отличается от ориентира 60–70% / 25–35% / 1–5%: значительная доля проверок приходится на контракт хранилища, API и архитектурные проверки. Не сокращаем полезные проверки ради формального процента. `test_villains.py::test_no_chain_of_commands_breaks_the_core` — один тест, перебирающий 78 125 цепочек команд.

## Что проверяется и что изолируется

| Уровень | Объект проверки | Подменено / изолировано |
|---|---|---|
| Unit | Доменные переходы, Dispatcher, каналы, Worker, границы архитектуры | `FakeSender` вместо сети; `FakeChannel`/`FakeRegistry` как stub/fake канала; `Delegating`-обёртки как spy/stub репозитория; `caplog` как spy логов |
| Integration | Контракт репозитория (память и SQLite), миграции, гонки, HTTP API, wiring приложения | В API unit-набора применяется `InMemoryNotificationRepository`; `monkeypatch` на `repo.get`/`repo.ping` — stub ошибок. В `tests/integration` репозиторий не подменяется: реальная SQLite создаётся миграциями в `tmp_path`; канал использует `FakeSender`, чтобы не обращаться в сеть |
| E2E | Полный путь API → SQLite → Worker → попытки доставки и повтор запроса | Реальная SQLite и миграции; `FakeSender` изолирует внешний HTTP-приёмник |

## Критичные сценарии и регрессионные тесты

- Создание → воркер → `delivered` с успешной попыткой: `tests/test_e2e_api_sqlite.py::test_create_wait_delivered_get_attempts_and_repeat_does_not_resend`, `tests/integration/test_api_sqlite.py::test_create_worker_and_get_persists_success`.
- Идемпотентность: повтор, конфликт тела, параллельные запросы: `tests/api/test_idempotency.py`, `tests/api/test_violations.py::test_n47_parallel_double_click_creates_one_notification`, `tests/integration/test_api_sqlite.py::test_idempotency_replay_conflict_and_replay_after_delivery` и `test_parallel_idempotent_requests_create_one_row`.
- Переходы Job: все пары и перебор цепочек — `tests/domain/test_notification.py`, `tests/domain/test_villains.py`.
- Отмена против захвата воркером: `tests/storage/test_concurrency.py::test_cancel_and_claim_race_applies_exactly_one`.
- Атомарность `finish`: `tests/storage/test_violations_storage.py::test_n46_delivered_always_has_successful_attempt`, `tests/storage/test_durability.py::test_finish_writes_status_and_attempts_together`.
- Повторный `run_once`/`finish` не отправляет и не записывает второй раз: `tests/storage/test_violations_storage.py::test_n48_worker_run_once_twice_calls_channel_once`, `test_n48_second_finish_returns_false_and_keeps_attempts`, `tests/test_worker.py::test_run_once_twice_does_not_send_again`.
- Единый формат ошибок и статусы: `tests/api/test_errors.py`, `tests/integration/test_api_sqlite.py::test_api_errors_have_unified_shape_and_do_not_persist`.
- Сбой Tool и пропавший канал не останавливают воркер: `tests/domain/test_dispatcher.py`, `tests/test_worker.py::test_run_once_channel_exception_becomes_internal_error_and_next_is_processed`, `test_run_once_channel_missing_from_registry_fails_with_internal_error`.
- Данные переживают перезапуск: `tests/storage/test_durability.py::test_notification_and_attempts_survive_restart`.
- Секрет из `recipient` не попадает в ошибки и логи: `tests/api/test_violations.py::test_hidden_token_in_recipient_is_not_echoed_in_errors_or_logs`.

## Покрытие

`pytest-cov` запускает coverage.py с измерением ветвей. Команда `pytest` включает покрытие и проверяет порог **94%** (`fail_under` в `pyproject.toml`). Последний полный замер: **96,05%** общего покрытия (строки + ветви). Порог выбран с запасом 2 п.п. от фактического результата; он не занижен ниже минимальных 85%.

Критичные модули в последнем отчёте: `domain/notification.py` — 99%, `domain/channel.py` — 98%, `api/routes.py` — 97%, `api/errors.py` — 92%, `storage/sql.py` — 91%, `worker.py` — 90%. Непокрытые участки — защитные ветви некорректного/нештатного ввода, отдельные ветви middleware и редкие ошибки SQL/воркера; основные переходы состояния, транзакционные гарантии и ошибки API покрыты сценарными тестами.

## Соглашения и запуск

Имена: `test_<что>_<условия>_<результат>`; структура AAA (Arrange, Act, Assert); общие фикстуры — `repo`, `client`, `tmp_path`. Тесты детерминированы: без сети и `sleep` (кроме теста запуска фонового воркера), независимы от порядка. Исключение: `test_villains.py` и `test_violations*.py` сохраняют имена из отчётов практик 3–4.

```bash
pytest
pytest tests/integration --no-cov  # отдельный набор без общего порога покрытия
pytest --cov-report=html  # htmlcov/index.html
ruff check .
```

E2E-тест рекомендован для локального прогона и уже реализован в `tests/test_e2e_api_sqlite.py`. Анализ предложений ИИ: [docs/testing-ai.md](testing-ai.md).
