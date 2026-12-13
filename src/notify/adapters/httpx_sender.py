"""Адаптер `HttpSender` на httpx: контракт ответа, таймауты, ограниченные повторы.

Одна операция `send` — это до `max_attempts` попыток POST на URL получателя.

Ответ получателя оценивается так (docs/tool-contract.md, «Tool 2: `WebhookChannel`»):

- `3xx`, `4xx` — отказ получателя, повторов нет (`rejected_by_receiver`); редиректы не выполняются;
- `5xx` — повтор, итог `receiver_error`;
- `2xx` — успех, только если выполнен контракт подтверждения: `Content-Type: application/json`,
  заголовок `X-Notification-Id` с тем же id, что в запросе, тело не больше 64 КиБ и (если задан)
  `body_check` принял тело; иначе `bad_response`, повтор разрешён;
- таймаут, обрыв соединения, код вне 200–599 — повтор (`timeout` или `bad_response`).

Время ограничено дважды: `attempt_timeout` на попытку (включая чтение тела) и `total_deadline`
на всю операцию. Последней попытке достаётся остаток до дедлайна, а новая попытка не начинается,
если вместе с паузой она не укладывается в дедлайн.

Повтор безопасен, потому что в каждом запросе уходит `X-Notification-Id`, по которому получатель
отсекает дубли (гарантия «хотя бы один раз»).

Тела ответов в результат не попадают, в логи тоже; URL получателя не логируется (S1).
"""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from notify.channels.http_sender import HttpSendResult
from notify.domain.channel import Attempt
from notify.domain.failure import FailureReason

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 64 * 1024
ID_HEADER = "X-Notification-Id"
EXPECTED_MEDIA_TYPE = "application/json"
MIN_ATTEMPT_TIMEOUT = 0.001  # httpx не принимает нулевой timeout; остаток дедлайна не меньше этого

RETRYABLE = frozenset(
    {FailureReason.TIMEOUT, FailureReason.BAD_RESPONSE, FailureReason.RECEIVER_ERROR}
)

# (тело ответа, notification_id) → тело подтверждает приём
BodyCheck = Callable[[bytes, str], bool]


@dataclass(frozen=True)
class _Outcome:
    """Итог одной попытки; `reason is None` — успех."""

    status_code: int | None
    reason: FailureReason | None
    note: str | None = None


def _bad(status_code: int | None, note: str) -> _Outcome:
    return _Outcome(status_code, FailureReason.BAD_RESPONSE, note)


class HttpxSender:
    """Реализация порта `HttpSender` поверх `httpx.Client` (потокобезопасно)."""

    def __init__(
        self,
        *,
        attempt_timeout: float = 5.0,
        max_attempts: int = 3,
        retry_pause: float = 1.0,
        total_deadline: float = 17.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        body_check: BodyCheck | None = None,
    ) -> None:
        if attempt_timeout <= 0 or total_deadline <= 0:
            raise ValueError("attempt_timeout and total_deadline must be positive")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if retry_pause < 0:
            raise ValueError("retry_pause must not be negative")
        self._attempt_timeout = attempt_timeout
        self._max_attempts = max_attempts
        self._retry_pause = retry_pause
        self._total_deadline = total_deadline
        self._sleep = sleep
        self._clock = clock
        self._body_check = body_check
        self._client = httpx.Client(transport=transport, follow_redirects=False)

    def close(self) -> None:
        self._client.close()

    # --- операция целиком ---

    def send(
        self,
        url: str,
        json_body: dict[str, str],
        headers: dict[str, str],
    ) -> HttpSendResult:
        deadline = self._clock() + self._total_deadline
        notification_id = self._notification_id(json_body, headers)
        attempts: list[Attempt] = []
        note: str | None = None

        for number in range(1, self._max_attempts + 1):
            attempt_started = self._clock()
            left = deadline - attempt_started
            timeout = max(min(self._attempt_timeout, left), MIN_ATTEMPT_TIMEOUT)
            started_at = datetime.now(UTC)
            outcome = self._attempt(url, json_body, headers, timeout, notification_id)
            duration_ms = max(0, round((self._clock() - attempt_started) * 1000))
            attempts.append(
                Attempt(
                    started_at=started_at,
                    duration_ms=duration_ms,
                    ok=outcome.reason is None,
                    status_code=outcome.status_code,
                    reason=outcome.reason,
                )
            )
            note = outcome.note
            if outcome.reason not in RETRYABLE or number == self._max_attempts:
                break
            if self._clock() + self._retry_pause >= deadline:
                break  # на ещё одну попытку времени не остаётся
            self._sleep(self._retry_pause)

        return HttpSendResult(tuple(attempts), note=note)

    # --- одна попытка ---

    def _attempt(
        self,
        url: str,
        json_body: Mapping[str, str],
        headers: Mapping[str, str],
        timeout: float,
        notification_id: str | None,
    ) -> _Outcome:
        attempt_deadline = self._clock() + timeout
        try:
            request = self._client.build_request(
                "POST", url, json=json_body, headers=headers, timeout=httpx.Timeout(timeout)
            )
            response = self._client.send(request, stream=True)
        except httpx.TimeoutException:
            return _Outcome(None, FailureReason.TIMEOUT)
        except httpx.HTTPError as error:
            return _bad(None, f"transport error: {type(error).__name__}")

        try:
            return self._judge(response, notification_id, attempt_deadline)
        except httpx.TimeoutException:
            return _Outcome(response.status_code, FailureReason.TIMEOUT)
        except httpx.HTTPError as error:
            return _bad(response.status_code, f"transport error: {type(error).__name__}")
        finally:
            response.close()

    def _judge(
        self, response: httpx.Response, notification_id: str | None, attempt_deadline: float
    ) -> _Outcome:
        code = response.status_code
        if 300 <= code < 500:
            return _Outcome(code, FailureReason.REJECTED_BY_RECEIVER)
        if 500 <= code < 600:
            return _Outcome(code, FailureReason.RECEIVER_ERROR)
        if not 200 <= code < 300:
            return _bad(code, f"HTTP {code}: status outside 200-599")

        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
            return _bad(code, f"HTTP {code}: response is larger than 64 KiB")
        body = self._read_body(response, attempt_deadline)
        if body is None:
            return _bad(code, f"HTTP {code}: response is larger than 64 KiB")

        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != EXPECTED_MEDIA_TYPE:
            return _bad(code, f"HTTP {code}: Content-Type is not {EXPECTED_MEDIA_TYPE}")
        if notification_id is not None and response.headers.get(ID_HEADER) != notification_id:
            return _bad(code, f"HTTP {code}: {ID_HEADER} is missing or differs from the request")
        if self._body_check is not None and not self._body_confirms(body, notification_id):
            return _bad(code, f"HTTP {code}: response body does not confirm acceptance")
        return _Outcome(code, None)

    def _read_body(self, response: httpx.Response, attempt_deadline: float) -> bytes | None:
        """Читает не больше лимита; `None`, если ответ длиннее. Медленное чтение — таймаут."""
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                return None
            chunks.append(chunk)
            if self._clock() >= attempt_deadline:
                raise httpx.ReadTimeout("response was not read within the attempt timeout")
        return b"".join(chunks)

    def _body_confirms(self, body: bytes, notification_id: str | None) -> bool:
        assert self._body_check is not None
        try:
            return bool(self._body_check(body, notification_id or ""))
        except Exception as error:
            logger.warning("body_check failed: %s", type(error).__name__)
            return False

    @staticmethod
    def _notification_id(json_body: Mapping[str, str], headers: Mapping[str, str]) -> str | None:
        return httpx.Headers(headers).get(ID_HEADER) or json_body.get("notification_id")
