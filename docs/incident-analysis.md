# Разбор отказа внешней зависимости по журналу (п. 7.6)

Сценарий: получатель webhook отвечает дольше таймаута. Нужно по журналу понять, что случилось с Job, и отделить то, что журнал доказывает, от гипотез.

## Как воспроизвести

Воспроизведение не требует сети: тест поднимает локальный fake-получатель (`tests/external/fake_receiver.py`, практика 6), настоящие SQLite, воркер и `HttpxSender`, а получателю велит отвечать на каждую попытку дольше таймаута.

```bash
pip install -e ".[dev,storage,api,adapters]"
pytest tests/external/test_incident_log.py --no-cov -s
```

Что делает тест (`reproduce`):

1. `POST /notifications` с `X-Correlation-ID: req-incident-create`, адресом получателя и секретным токеном в query.
2. `Worker.run_once()`: три попытки, каждая заканчивается таймаутом.
3. `GET /notifications/{id}` с `X-Correlation-ID: req-incident-get`.
4. Собирает записи журнала по `job_id` и по ID обоих запросов и проверяет, что токена и текста сообщения в журнале нет.

Тест второго вида (`test_timeout_does_not_prove_...`) сверяет вывод со стороной получателя.

## Исход Job

`GET /notifications/{id}` вернул `status = failed`, `failure_reason = timeout`, три попытки. Тело ответа получателя не сохраняется, поэтому в истории попыток только коды и причины.

## Безопасный фрагмент журнала одной Job

Записи в порядке записи (вывод теста, `job_id` и время сокращены до читаемого вида, остальные поля без изменений). Адреса получателя и текста сообщения здесь нет по построению.

```json
{"ts": "…55.001Z", "level": "INFO", "logger": "notify.api.routes", "event": "job.accepted", "correlation_id": "req-incident-create", "operation": "create_job", "outcome": "accepted", "job_id": "e9ac4b27-…", "request_correlation_id": "req-incident-create", "channel": "webhook", "to_status": "accepted"}
{"ts": "…55.002Z", "level": "INFO", "logger": "notify.api.middleware", "event": "http.request.completed", "correlation_id": "req-incident-create", "operation": "http_request", "outcome": "ok", "method": "POST", "path": "/notifications", "status": 201, "duration_ms": 53, "job_id": "e9ac4b27-…"}
{"ts": "…55.005Z", "level": "INFO", "logger": "notify.worker", "event": "job.started", "correlation_id": "req-incident-create", "job_id": "e9ac4b27-…", "request_correlation_id": "req-incident-create", "operation": "send_job", "outcome": "started", "channel": "webhook", "from_status": "accepted", "to_status": "sending"}
{"ts": "…55.914Z", "level": "WARNING", "logger": "notify.worker", "event": "job.finished", "correlation_id": "req-incident-create", "job_id": "e9ac4b27-…", "request_correlation_id": "req-incident-create", "operation": "send_job", "outcome": "failed", "from_status": "sending", "to_status": "failed", "error_code": "timeout", "attempts": 3, "duration_ms": 907}
{"ts": "…55.920Z", "level": "INFO", "logger": "notify.api.middleware", "event": "http.request.completed", "correlation_id": "req-incident-get", "operation": "http_request", "outcome": "ok", "method": "GET", "path": "/notifications/{id}", "status": 200, "duration_ms": 4, "job_id": "e9ac4b27-…"}
```

Как читать: запрос создания (`req-incident-create`) принят и ответил `201` за 53 мс; воркер, действуя от его имени, взял Job и через 907 мс записал `failed/timeout` после трёх попыток; позднее запрос состояния (`req-incident-get`, свой ID) увидел ту же Job (`job_id`). `duration_ms` воркера в тесте мал из-за короткого таймаута тестового адаптера; в рабочей настройке три попытки по 5 с и паузы дают около 17 с.

## Что подтверждает журнал

| Факт | Откуда видно |
|---|---|
| Job принята запросом `req-incident-create` и получила `job_id` | `job.accepted` |
| Воркер захватил Job и начал отправку | `job.started` |
| Отправка закончилась отказом с причиной `timeout` после 3 попыток | `job.finished`: `outcome`, `error_code`, `attempts` |
| Общая длительность отправки | `job.finished.duration_ms` |
| Запрос создания не получил ошибку, ответ клиенту `201` | `http.request.completed` создания |
| Состояние Job запрашивали отдельным запросом, и он увидел `failed` | `http.request.completed` с `req-incident-get` и тем же `job_id` |
| Получателю ушёл заголовок `X-Correlation-ID: req-incident-create` | значение берётся из записи Job; сверяется на стороне получателя |
| Секрет из адреса и текст сообщения в журнал не попали | тесты `test_no_secrets.py` и `test_incident_log.py` |

## Гипотезы

| Гипотеза | Чем проверить |
|---|---|
| Получатель действительно медленный или перегружен | метрики и логи получателя за это время |
| Проблема сети между Notify и получателем | `traceroute`/логи сетевого оборудования; повторный запрос на тот же адрес |
| Адрес получателя указан неверно (клиент ошибся) | `GET /notifications/{id}`: поле `recipient`; проверка адреса `curl` |
| Получатель принял сообщение и обработал, но не успел ответить | логи получателя по `X-Notification-Id` (`job_id`) или `X-Correlation-ID` |
| Таймаут настроен слишком коротко для этого получателя | `HTTP_ATTEMPT_TIMEOUT_SECONDS`, статистика длительности ответов получателя |

## Чего по журналу установить нельзя

- **Произошёл ли внешний эффект.** Таймаут не доказывает, что получатель не обработал сообщение: ответ мог потеряться или запоздать. Второй тест показывает именно это: Notify записал `failed/timeout`, а `FakeReceiver` принял сообщение (`accepted_messages == 1`) и отсёк два повтора как дубли (`duplicate_requests == 2`). Для проверки нужны данные получателя: логи и таблица дедупликации по `X-Notification-Id`. Поэтому гарантия «хотя бы один раз», а `failed` означает «Notify не получил подтверждения», а не «сообщение не доставлено».
- **Где именно ушло время:** в соединении, в ожидании ответа или в чтении тела. Журнал даёт общую длительность и причину последней попытки; подробности по попыткам (`started_at`, `duration_ms`, `status_code`, `reason`) есть в `GET /notifications/{id}`, но не в журнале.
- **Какой адрес и какое сообщение были у Job.** Их в журнал не пишем; данные берутся из `GET /notifications/{id}`.
- **Что ответил получатель** (кроме кода). Тела ответов не сохраняются.
- **Как вёл себя получатель после таймаута.** Notify после `failed` больше не обращается к нему.
- **Что произошло до приёма запроса:** запросы, отклонённые на уровне сети или балансировщика, в журнал приложения не попадают.

## Что нужно для проверки гипотез

1. Логи и метрики получателя за интервал `job.started` … `job.finished`.
2. Идентификаторы для сверки: `job_id` (он же `X-Notification-Id`) и `request_correlation_id` (он же `X-Correlation-ID` у получателя).
3. Состояние дедупликации получателя по `X-Notification-Id`.
4. Историю попыток Job (`GET /notifications/{id}`) для распределения времени по попыткам.
