# Журнал и диагностика

Notify пишет структурированный журнал: одна JSON-запись на строку в stdout. Решение и альтернативы — [ADR-0006](adr/0006-structured-logging-and-correlation.md). Разбор конкретного отказа — [incident-analysis.md](incident-analysis.md).

## Настройка

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Уровень корневого логгера; неизвестное значение останавливает запуск |
| `LOG_FORMAT` | `json` | `json` для сборщика логов, `text` для чтения глазами; другое значение останавливает запуск |

Настройка выполняется один раз при сборке приложения (`notify.main.create`).

## Поля записи

Есть в каждой записи: `ts` (UTC, миллисекунды, суффикс `Z`), `level`, `logger`, `event`. Поля с пустым значением в запись не попадают.

| Поле | Где есть | Смысл |
|---|---|---|
| `correlation_id` | HTTP-запросы и события Job | ID запроса (или ID запроса создания для обработки воркером) |
| `request_correlation_id` | события Job | ID запроса, который создал Job (хранится в БД) |
| `job_id` | события Job, запросы к конкретной Job | id уведомления |
| `advice_id` | события advice и HTTP-запросы к предложению | id предложения агента |
| `action` | `advice.created` | предложенное действие из закрытого перечня |
| `decision` | события решения | `accepted` или `rejected` |
| `violation` | `advice.rejected` | код нарушения ответа агента из закрытого перечня |
| `operation` | события | `create_job`, `cancel_job`, `send_job`, `http_request`, `worker_poll`, `analyze_job`, `decide_advice` |
| `outcome` | события | `accepted`, `replayed`, `cancelled`, `started`, `delivered`, `failed`, `finish_lost`, `ok`, `error`, `created`, `rejected`, `saved`, `conflict` |
| `error_code` | при отказе | код отказа: причина `failed` (`timeout`, `receiver_error`, ...) или код ошибки API (`not_found`, ...) |
| `from_status`, `to_status` | переходы | старое и новое состояние |
| `duration_ms`, `attempts` | завершение | длительность и число попыток доставки |
| `method`, `path`, `status` | `http.request.completed` | метод, **шаблон** пути, код ответа |
| `exc_type` | ошибки | только имя типа исключения |

`correlation_id` у события — это ID того запроса или обработки, которые его записали. `request_correlation_id` — ID запроса создания. У событий создания они совпадают, у событий воркера тоже (воркер работает от имени запроса создания), у `GET` и `cancel` `correlation_id` свой.

## События

| Событие | Уровень | Когда |
|---|---|---|
| `job.accepted` | INFO | Job создана (`201`) |
| `job.replayed` | INFO | идемпотентный повтор (`200`), `current_status` — текущее состояние |
| `job.cancelled` | INFO | отмена из `accepted` |
| `job.started` | INFO | воркер захватил Job (`accepted → sending`) |
| `job.finished` | INFO (`delivered`), WARNING (`failed`) | итог записан в БД; для `failed` есть `error_code` |
| `job.finish_lost` | WARNING | итог не записан: Job уже не в `sending` (например, `interrupted`) |
| `dispatch.channel_raised`, `dispatch.lookup_failed` | ERROR | сбой в коде канала или реестра; Job станет `failed/internal_error` |
| `worker.job_error`, `worker.queue_error`, `worker.loop_error` | ERROR | сбой воркера или БД; цикл продолжается |
| `channel.log.written` | INFO | `LogChannel` отправил (длина сообщения, без текста) |
| `http.request.completed` | INFO / WARNING (4xx) / ERROR (5xx) | один раз на HTTP-запрос |
| `http.unhandled_exception` | ERROR | необработанное исключение в API (`500`) |
| `advice.created` | INFO | предложение агента сохранено |
| `advice.replayed` | INFO | повторный запрос анализа вернул существующее предложение |
| `advice.rejected` | WARNING | ответ агента отклонён, агент завершился ошибкой или истёк таймаут |
| `advice.decision_saved` | INFO | решение оператора сохранено |
| `advice.decision_replayed` | INFO | повтор того же решения |
| `advice.decision_conflict` | WARNING | выбор или комментарий отличаются от уже сохранённого решения |

## Как найти события

Все записи одной Job:

```bash
docker compose logs app | grep '"job_id": "<id>"'
# или, если журнал в файле:
jq -c 'select(.job_id == "<id>")' notify.log
```

Все записи одного запроса: `jq -c 'select(.correlation_id == "<X-Correlation-ID>")'`. Запросы, создавшие и обработавшие Job: `select(.request_correlation_id == "<id>")`.

ID запроса возвращается клиенту в заголовке `X-Correlation-ID` и в `error.correlation_id`; клиент может передать свой.

## Анализ и решение оператора

События анализа и решения имеют разные `correlation_id` (это разные HTTP-запросы), но связываются общими `job_id` и `advice_id`. Запрос чтения предложения также содержит `job_id` и `advice_id` в `http.request.completed`.

```bash
# Вся история анализа и решения по уведомлению
docker compose logs app | jq -c 'select(.job_id == "<job_id>")'
# Только записи по конкретному предложению
docker compose logs app | jq -c 'select(.advice_id == "<advice_id>")'
# Отказы проверки ответа агента
docker compose logs app | jq -c 'select(.event == "advice.rejected" and .job_id == "<job_id>")'
```

Фрагмент безопасного журнала из `pytest -s tests/observability/test_advice_log.py` (один запрос анализа, решение и отказ проверки на отдельной Job):

```jsonl
{"ts":"2026-12-26T07:42:55.009Z","level":"INFO","logger":"notify.domain.advice_service","event":"advice.created","correlation_id":"req-analyze","operation":"analyze_job","outcome":"created","job_id":"e85b2d18-5401-4f7b-a0cb-b848b030f363","advice_id":"e3791b9e-9fe6-4c18-a655-2186a4269753","action":"contact_receiver_owner","request_correlation_id":"req-analyze"}
{"ts":"2026-12-26T07:42:55.018Z","level":"INFO","logger":"notify.domain.advice_service","event":"advice.decision_saved","correlation_id":"req-decide","operation":"decide_advice","outcome":"saved","job_id":"e85b2d18-5401-4f7b-a0cb-b848b030f363","advice_id":"e3791b9e-9fe6-4c18-a655-2186a4269753","decision":"accepted"}
{"ts":"2026-12-26T07:42:55.037Z","level":"WARNING","logger":"notify.domain.advice_service","event":"advice.rejected","correlation_id":"req-reject","operation":"analyze_job","outcome":"rejected","job_id":"01692c7d-01f3-47e2-b12f-db5db141608e","error_code":"advisor_invalid_response","violation":"unknown_action"}
```

У первого и второго события разные `correlation_id`, общий `job_id` и `advice_id`; третье показывает код отказа проверки без текста ответа агента.

## Что нельзя писать в журнал

- адрес получателя целиком или частично (токен может быть в хосте, пути или query);
- текст сообщения и любое содержимое пользователя;
- тела ответов получателя;
- `reason`, `evidence` и полный ответ агента;
- комментарий оператора (`comment`);
- текст и трассировку исключений (только `exc_type`);
- фактический путь запроса (в нём может оказаться что угодно): пишется шаблон `/notifications/{id}`;
- значения заголовков, кроме `X-Correlation-ID`.

Для этого есть `log_event(logger, event, **fields)`: свободный текст в нём не предусмотрен. Сторонние логгеры обуздываются в `configure_logging`: `httpx` и `httpcore` — WARNING, access-лог uvicorn отключён. Тесты `tests/observability/test_no_secrets.py` подставляют искусственный секрет в адрес, сообщение, путь, комментарий оператора и текст исключения агента и проверяют, что его нет ни в одной строке журнала. Сквозная корреляция советов проверяется в `tests/observability/test_advice_log.py`.

## Как добавить событие

1. Дать имя `<объект>.<действие>`, добавить в таблицу выше.
2. Писать только через `log_event`, поля — идентификаторы, коды, числа.
3. Для кода в потоках, запущенных вручную, привязать контекст: `with bind(job_id=..., correlation_id=...)`.
4. Добавить проверку в `tests/observability/`.
