# Liveness и readiness

- `GET /health/live` всегда отвечает `200 {"status":"alive"}`. Проверка не обращается к БД и
  отвечает только на вопрос, жив ли HTTP-процесс.
- `GET /health/ready` вызывает `repo.ping()` (`SELECT 1`). При успехе возвращает
  `200 {"status":"ready","checks":{"database":"ok"}}`; при ошибке —
  `503 {"status":"unavailable","checks":{"database":"down"}}`.
- После восстановления PostgreSQL приложение не требуется перезапускать: PostgreSQL engine
  использует `pool_pre_ping`.

## Проверка через Compose

```bash
docker compose up -d
curl -i http://localhost:8000/health/ready
docker compose stop postgres
curl -i http://localhost:8000/health/ready   # ожидается 503
curl -i http://localhost:8000/health/live    # ожидается 200
docker compose start postgres
# Подождать готовности PostgreSQL и повторять readiness до 200.
curl -i http://localhost:8000/health/ready  # ожидается 200 без restart app
```

После восстановления дополнительно отправить `POST /notifications`, чтобы проверить не только
health endpoint, но и рабочую запись в БД. Для диагностики состояния контейнеров используйте
`docker compose ps` и `docker compose logs app postgres`.
