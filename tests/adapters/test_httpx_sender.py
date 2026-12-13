"""HttpxSender на `httpx.MockTransport`: контракт ответа, таймауты, повторы (практика 6).

Без сети и реальных пауз: время и `sleep` подменены `FakeClock`, а зависший ответ получатель
имитирует тем, что двигает часы на выданный адаптером timeout и бросает `ReadTimeout`.
"""

import httpx
import pytest

from notify.adapters.httpx_sender import MAX_RESPONSE_BYTES, HttpxSender
from notify.channels.webhook import WebhookChannel
from notify.domain.channel import SendContext
from notify.domain.failure import FailureReason as R

URL = "https://example.org/hook"
NID = "7b1f6f5e-2f4a-4a43-8f8e-6a1c2d3e4f50"
HEADERS = {
    "Content-Type": "application/json",
    "X-Notification-Id": NID,
    "X-Correlation-ID": "corr-1",
}
BODY = {"notification_id": NID, "message": "Hello"}
SECRET = "SECRET-BODY-TEXT"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Script:
    """Обработчик MockTransport: отдаёт заготовленные ответы по очереди (последний повторяется)."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses[min(len(self.requests), len(self.responses)) - 1]
        if isinstance(item, Exception):
            raise item
        return item(request) if callable(item) else item


def ack(**overrides) -> httpx.Response:
    """Корректное подтверждение получателя: 200, JSON, эхо `X-Notification-Id`."""
    headers = {
        "X-Notification-Id": NID,
        "Content-Type": "application/json",
        **overrides.pop("headers", {}),
    }
    kwargs = {"json": {"accepted": True, "notification_id": NID}, **overrides}
    return httpx.Response(200, headers=headers, **kwargs)


def make(script, clock=None, **kwargs):
    clock = clock or FakeClock()
    sender = HttpxSender(
        transport=httpx.MockTransport(script), sleep=clock.sleep, clock=clock, **kwargs
    )
    return sender, clock


def send(sender: HttpxSender):
    return sender.send(URL, BODY, HEADERS)


def hang(clock: FakeClock):
    """Получатель молчит: ждём ровно столько, сколько разрешил адаптер, и бросаем таймаут."""

    def handler(request: httpx.Request) -> httpx.Response:
        clock.advance(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("no response", request=request)

    return handler


class TrackedStream(httpx.SyncByteStream):
    def __init__(self, data: bytes, on_chunk=None) -> None:
        self.data = data
        self.on_chunk = on_chunk
        self.fully_read = False

    def __iter__(self):
        if self.on_chunk:
            self.on_chunk()
        yield self.data
        self.fully_read = True


# --- 6.1: успешный вызов ---


def test_send_with_valid_ack_succeeds_with_one_attempt():
    # Arrange
    script = Script(ack())
    sender, _ = make(script)

    # Act
    result = send(sender)

    # Assert
    assert result.ok is True
    assert result.status_code == 200
    assert result.detail is None
    assert len(result.attempts) == 1 and result.attempts[0].ok is True
    assert result.attempts[0].reason is None


def test_send_posts_json_body_and_all_headers_to_recipient_url():
    # Arrange
    script = Script(ack())
    sender, _ = make(script)

    # Act
    send(sender)

    # Assert
    request = script.requests[0]
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["X-Notification-Id"] == NID
    assert request.headers["X-Correlation-ID"] == "corr-1"
    assert request.headers["Content-Type"] == "application/json"
    assert httpx.Response(200, content=request.content).json() == BODY


@pytest.mark.parametrize(
    "content_type", ["application/json; charset=utf-8", "Application/JSON"], ids=["charset", "case"]
)
def test_send_accepts_json_content_type_with_parameters_and_any_case(content_type):
    # Arrange
    response = ack(headers={"Content-Type": content_type})
    sender, _ = make(Script(response))

    # Act / Assert
    assert send(sender).ok is True


def test_send_with_redirect_does_not_follow_it_and_rejects_without_retry():
    # Arrange
    script = Script(httpx.Response(301, headers={"Location": "https://example.org/other"}))
    sender, clock = make(script)

    # Act
    result = send(sender)

    # Assert
    assert len(script.requests) == 1
    assert (result.ok, result.reason, result.status_code) == (False, R.REJECTED_BY_RECEIVER, 301)
    assert clock.sleeps == []


# --- 6.2: контракт ответа (статус и заголовки) ---


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"accepted": True}),
        httpx.Response(200, json={"accepted": True}, headers={"X-Notification-Id": "other-id"}),
        httpx.Response(
            200,
            content=b"<html></html>",
            headers={"X-Notification-Id": NID, "Content-Type": "text/html"},
        ),
        httpx.Response(200, content=b"{}", headers={"X-Notification-Id": NID}),
    ],
    ids=["no-id-header", "other-id", "html-content-type", "no-content-type"],
)
def test_send_when_headers_break_contract_fails_with_bad_response_after_retries(response):
    # Arrange
    script = Script(response)
    sender, _ = make(script)

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason, result.status_code) == (False, R.BAD_RESPONSE, 200)
    assert len(result.attempts) == 3
    assert all(attempt.reason is R.BAD_RESPONSE for attempt in result.attempts)
    assert result.detail.startswith("HTTP 200:")


def test_send_when_body_is_read_but_headers_break_contract_fails_with_bad_response():
    # Arrange: тело корректное и прочитано целиком, а заголовок подтверждения отсутствует
    stream = TrackedStream(b'{"accepted": true}')
    response = httpx.Response(200, headers={"Content-Type": "application/json"}, stream=stream)
    sender, _ = make(Script(response), max_attempts=1)

    # Act
    result = send(sender)

    # Assert
    assert stream.fully_read is True
    assert (result.ok, result.reason) == (False, R.BAD_RESPONSE)
    assert "X-Notification-Id" in result.detail


@pytest.mark.parametrize("code", [199, 600], ids=["below-200", "above-599"])
def test_send_when_status_is_outside_200_599_fails_with_bad_response_and_retries(code):
    # Arrange
    sender, _ = make(Script(httpx.Response(code)))

    # Act
    result = send(sender)

    # Assert
    assert (result.reason, result.status_code, len(result.attempts)) == (R.BAD_RESPONSE, code, 3)


def test_send_with_ack_exactly_at_size_limit_succeeds():
    # Arrange
    sender, _ = make(Script(ack(json=None, content=b"x" * MAX_RESPONSE_BYTES)))

    # Act / Assert
    assert send(sender).ok is True


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "streamed"])
def test_send_with_ack_over_size_limit_fails_with_bad_response(declared):
    # Arrange
    data = b"x" * (MAX_RESPONSE_BYTES + 1)
    if declared:
        response = ack(json=None, content=data)
    else:
        response = httpx.Response(
            200,
            headers={"X-Notification-Id": NID, "Content-Type": "application/json"},
            stream=TrackedStream(data),
        )
    sender, _ = make(Script(response), max_attempts=1)

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason) == (False, R.BAD_RESPONSE)
    assert "64 KiB" in result.detail


def test_send_when_connection_breaks_while_reading_body_fails_with_bad_response():
    # Arrange
    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            raise httpx.ReadError("connection reset")

    headers = {"X-Notification-Id": NID, "Content-Type": "application/json"}
    sender, _ = make(
        Script(lambda request: httpx.Response(200, headers=headers, stream=BrokenStream()))
    )

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason, result.status_code) == (False, R.BAD_RESPONSE, 200)
    assert len(result.attempts) == 3
    assert "connection reset" not in result.detail


# --- 6.4: ограничение ожидания ---


def test_send_when_receiver_hangs_times_out_within_total_deadline():
    # Arrange
    clock = FakeClock()
    sender, _ = make(Script(hang(clock)), clock)
    started = clock.now

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason, result.status_code) == (False, R.TIMEOUT, None)
    assert len(result.attempts) == 3
    assert clock.now - started <= 17.0
    assert [a.duration_ms for a in result.attempts] == [5000, 5000, 5000]
    assert clock.sleeps == [1.0, 1.0]


def test_send_gives_last_attempt_only_the_time_left_before_deadline():
    # Arrange: 5 с + пауза 1 с + остаток 2 с = 8 с, третьей попытки нет
    clock = FakeClock()
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return hang(clock)(request)

    sender, _ = make(Script(handler), clock, total_deadline=8.0)
    started = clock.now

    # Act
    result = send(sender)

    # Assert
    assert timeouts == [5.0, 2.0]
    assert len(result.attempts) == 2 and result.reason is R.TIMEOUT
    assert clock.now - started == 8.0


def test_send_does_not_start_new_attempt_when_pause_does_not_fit_into_deadline():
    # Arrange
    clock = FakeClock()
    sender, _ = make(Script(hang(clock)), clock, total_deadline=6.0)

    # Act
    result = send(sender)

    # Assert
    assert len(result.attempts) == 1
    assert clock.sleeps == []  # не ждали паузу ради попытки, которой не будет


def test_send_when_response_body_arrives_too_slowly_fails_with_timeout():
    # Arrange: заголовки пришли, а тело читалось дольше timeout попытки
    clock = FakeClock()
    stream = TrackedStream(b"{}", on_chunk=lambda: clock.advance(6.0))
    response = httpx.Response(
        200, headers={"X-Notification-Id": NID, "Content-Type": "application/json"}, stream=stream
    )
    sender, _ = make(Script(response), clock, max_attempts=1)

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason, result.status_code) == (False, R.TIMEOUT, 200)


# --- 6.5: ограниченные повторы ---


def test_send_when_receiver_fails_once_then_answers_ack_succeeds_on_second_attempt():
    # Arrange
    script = Script(httpx.Response(503), ack())
    sender, clock = make(script)

    # Act
    result = send(sender)

    # Assert
    assert result.ok is True
    assert [a.reason for a in result.attempts] == [R.RECEIVER_ERROR, None]
    assert [a.status_code for a in result.attempts] == [503, 200]
    assert clock.sleeps == [1.0]
    assert {r.headers["X-Notification-Id"] for r in script.requests} == {NID}  # защита от дублей


def test_send_when_receiver_always_answers_5xx_stops_after_max_attempts():
    # Arrange
    script = Script(httpx.Response(503, content=SECRET.encode()))
    sender, clock = make(script)

    # Act
    result = send(sender)

    # Assert
    assert (result.reason, result.detail, len(result.attempts)) == (R.RECEIVER_ERROR, "HTTP 503", 3)
    assert len(script.requests) == 3
    assert clock.sleeps == [1.0, 1.0]  # после последней попытки не ждём
    assert SECRET not in repr(result)


@pytest.mark.parametrize("code", [400, 404, 422, 499, 301, 302], ids=str)
def test_send_when_receiver_rejects_with_3xx_or_4xx_makes_exactly_one_attempt(code):
    # Arrange
    script = Script(httpx.Response(code), ack())
    sender, clock = make(script)

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason, result.status_code) == (False, R.REJECTED_BY_RECEIVER, code)
    assert len(script.requests) == 1 and clock.sleeps == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ConnectError("refused"), R.BAD_RESPONSE),
        (httpx.RemoteProtocolError("garbage"), R.BAD_RESPONSE),
        (httpx.ReadError("reset"), R.BAD_RESPONSE),
        (httpx.ConnectTimeout("slow connect"), R.TIMEOUT),
        (httpx.ReadTimeout("slow read"), R.TIMEOUT),
    ],
    ids=["connect-error", "protocol-error", "read-error", "connect-timeout", "read-timeout"],
)
def test_send_when_transport_fails_retries_and_reports_reason_without_error_text(error, reason):
    # Arrange
    script = Script(error)
    sender, _ = make(script)

    # Act
    result = send(sender)

    # Assert
    assert (result.reason, result.status_code, len(result.attempts)) == (reason, None, 3)
    assert "refused" not in result.detail and "garbage" not in result.detail


def test_send_reports_reason_of_the_last_attempt():
    # Arrange: таймаут, затем 503, затем 503
    clock = FakeClock()
    sender, _ = make(Script(hang(clock), httpx.Response(503)), clock)

    # Act
    result = send(sender)

    # Assert
    assert [a.reason for a in result.attempts] == [R.TIMEOUT, R.RECEIVER_ERROR, R.RECEIVER_ERROR]
    assert (result.reason, result.status_code) == (R.RECEIVER_ERROR, 503)


def test_send_with_max_attempts_one_does_not_retry():
    # Arrange
    sender, clock = make(Script(httpx.Response(503)), max_attempts=1)

    # Act
    result = send(sender)

    # Assert
    assert len(result.attempts) == 1 and clock.sleeps == []


# --- содержимое: хук body_check (6.3 подключает проверку из main) ---


def test_send_passes_body_and_notification_id_to_body_check_and_accepts_its_approval():
    # Arrange
    seen = []

    def check(body: bytes, notification_id: str) -> bool:
        seen.append((body, notification_id))
        return True

    sender, _ = make(Script(ack(json=None, content=b'{"ok":1}')), body_check=check)

    # Act
    result = send(sender)

    # Assert
    assert result.ok is True
    assert seen == [(b'{"ok":1}', NID)]


@pytest.mark.parametrize("check", ["rejects", "raises"])
def test_send_when_body_check_rejects_or_crashes_fails_with_bad_response_and_retries(check):
    # Arrange
    def rejects(body: bytes, notification_id: str) -> bool:
        return False

    def raises(body: bytes, notification_id: str) -> bool:
        raise RuntimeError(SECRET)

    body_check = {"rejects": rejects, "raises": raises}[check]
    sender, _ = make(Script(ack(json=None, content=SECRET.encode())), body_check=body_check)

    # Act
    result = send(sender)

    # Assert
    assert (result.ok, result.reason, len(result.attempts)) == (False, R.BAD_RESPONSE, 3)
    assert "does not confirm" in result.detail
    assert SECRET not in result.detail


# --- настройки ---


@pytest.mark.parametrize(
    "kwargs",
    [
        {"attempt_timeout": 0},
        {"total_deadline": 0},
        {"max_attempts": 0},
        {"retry_pause": -1},
    ],
    ids=["timeout-0", "deadline-0", "attempts-0", "pause-negative"],
)
def test_constructor_with_invalid_setting_raises_value_error(kwargs):
    # Act / Assert
    with pytest.raises(ValueError):
        HttpxSender(**kwargs)


def test_default_settings_match_contract():
    # Arrange / Act
    sender = HttpxSender()

    # Assert
    assert (sender._attempt_timeout, sender._max_attempts) == (5.0, 3)
    assert (sender._retry_pause, sender._total_deadline) == (1.0, 17.0)
    sender.close()


# --- вместе с WebhookChannel ---


def test_webhook_channel_with_httpx_sender_delivers_and_sends_ids_in_headers():
    # Arrange
    script = Script(ack())
    sender, _ = make(script)
    ctx = SendContext(NID, "corr-9")

    # Act
    result = WebhookChannel(sender).send(URL, "Hello", ctx)

    # Assert
    assert result.ok is True
    assert script.requests[0].headers["X-Correlation-ID"] == "corr-9"
    assert script.requests[0].headers["X-Notification-Id"] == NID


def test_webhook_channel_with_contract_violation_returns_bad_response_with_readable_detail():
    # Arrange
    sender, _ = make(Script(httpx.Response(200, json={"accepted": True})))

    # Act
    result = WebhookChannel(sender).send(URL, "Hello", SendContext(NID, "corr-9"))

    # Assert
    assert (result.ok, result.reason, len(result.attempts)) == (False, R.BAD_RESPONSE, 3)
    assert "X-Notification-Id" in result.detail
