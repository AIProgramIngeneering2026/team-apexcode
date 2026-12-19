"""Ядро целиком: Registry + Dispatcher + настоящие каналы (log, webhook с FakeSender).

Проверяет, что части двух участников работают вместе и что `Dispatcher` не знает
конкретных каналов: новый канал подключается регистрацией в `Registry`.
"""

import logging

import pytest

from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.channel import SendContext
from notify.domain.dispatcher import Dispatcher
from notify.domain.errors import InvalidParams, InvalidTransition, UnknownChannel
from notify.domain.failure import FailureReason as R
from notify.domain.notification import Notification
from notify.domain.notification import NotificationStatus as S
from tests.domain.fakes import FakeChannel

URL = "https://example.org/hook"


class LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def make_log_channel() -> tuple[LogChannel, LogCollector]:
    """Канал с собственным логгером: он не зарегистрирован в `logging`.

    Так тесты не меняют глобальное состояние и не влияют друг на друга.
    """
    logger = logging.Logger("test.core_integration.log", level=logging.INFO)
    collector = LogCollector()
    logger.addHandler(collector)
    return LogChannel(logger), collector


def process(registry: Registry, channel: str, recipient: str, message: str = "Hello"):
    """Путь воркера: создать, захватить (`accepted → sending`), отдать Dispatcher."""
    notification = Notification.create(channel, recipient, message)
    notification.start()
    ctx = SendContext(notification.id, "corr-1")
    result = Dispatcher(registry).process(notification, ctx)
    return notification, result


# --- обычный путь через реальные каналы ---


def test_process_through_registry_with_log_channel_delivers_and_logs_event_without_text():
    # Arrange
    log_channel, collector = make_log_channel()

    # Act
    notification, result = process(Registry([log_channel]), "log", "ops-team", "Сборка готова")

    # Assert
    assert notification.status is S.DELIVERED
    assert len(result.attempts) == 1
    record = collector.records[0]
    assert record.event == "channel.log.written"
    assert record.fields["job_id"] == notification.id
    assert record.fields["correlation_id"] == "corr-1"
    assert "Сборка готова" not in repr(record.__dict__)  # текст сообщения не пишется в журнал


def test_process_through_registry_with_webhook_delivers_and_sends_ids_in_headers():
    # Arrange
    sender = FakeSender([200])

    # Act
    notification, _ = process(Registry([WebhookChannel(sender)]), "webhook", URL)

    # Assert
    assert notification.status is S.DELIVERED
    headers = sender.calls[0]["headers"]
    assert headers["X-Notification-Id"] == notification.id
    assert headers["X-Correlation-ID"] == "corr-1"


@pytest.mark.parametrize(
    ("outcomes", "status", "reason", "attempts"),
    [
        ([200], S.DELIVERED, None, 1),
        ([503, 200], S.DELIVERED, None, 2),
        ([503], S.FAILED, R.RECEIVER_ERROR, 3),
        ([404], S.FAILED, R.REJECTED_BY_RECEIVER, 1),
        ([301], S.FAILED, R.REJECTED_BY_RECEIVER, 1),
        ([R.TIMEOUT], S.FAILED, R.TIMEOUT, 3),
        ([R.BAD_RESPONSE], S.FAILED, R.BAD_RESPONSE, 3),
        ([R.TIMEOUT, 503, 503], S.FAILED, R.RECEIVER_ERROR, 3),
    ],
)
def test_process_with_webhook_outcome_gives_expected_status_reason_and_attempts(
    outcomes, status, reason, attempts
):
    # Arrange
    registry = Registry([WebhookChannel(FakeSender(outcomes))])

    # Act
    notification, result = process(registry, "webhook", URL)

    # Assert
    assert notification.status is status
    assert notification.failure_reason is reason
    assert len(result.attempts) == attempts


# --- падение Tool и пропавший канал ---


def test_process_when_sender_crashes_sets_internal_error_and_next_one_is_delivered():
    # Arrange
    class CrashingSender:
        def send(self, url, json_body, headers):
            raise ConnectionError("socket exploded")

    log_channel, _ = make_log_channel()
    registry = Registry([WebhookChannel(CrashingSender()), log_channel])

    # Act
    crashed, _ = process(registry, "webhook", URL)
    after, _ = process(registry, "log", "ops-team")

    # Assert
    assert (crashed.status, crashed.failure_reason) == (S.FAILED, R.INTERNAL_ERROR)
    assert after.status is S.DELIVERED


def test_process_when_channel_not_registered_fails_with_internal_error_and_no_log_record():
    # Arrange
    log_channel, collector = make_log_channel()

    # Act
    notification, result = process(Registry([log_channel]), "telegram", "@ivan")

    # Assert
    assert notification.status is S.FAILED
    assert notification.failure_reason is R.INTERNAL_ERROR
    assert notification.failure_detail == "channel not registered"
    assert result.attempts == ()
    assert collector.records == []


def test_process_with_invalid_params_at_send_time_fails_with_invalid_params():
    # Arrange: защитная проверка в send, API такой запрос отклонил бы ещё при создании
    log_channel, collector = make_log_channel()

    # Act
    notification, result = process(Registry([log_channel]), "log", "")

    # Assert
    assert (notification.status, notification.failure_reason) == (S.FAILED, R.INVALID_PARAMS)
    assert result.attempts == ()
    assert collector.records == []


def test_process_second_time_raises_invalid_transition_and_sends_only_once():
    # Arrange
    log_channel, collector = make_log_channel()
    registry = Registry([log_channel])
    notification, _ = process(registry, "log", "ops-team")

    # Act / Assert
    with pytest.raises(InvalidTransition):
        Dispatcher(registry).process(notification, SendContext(notification.id, "corr-2"))
    assert len(collector.records) == 1


# --- новый канал без правки Dispatcher ---


def test_process_with_channel_added_only_by_registration_delivers():
    # Arrange
    sms = FakeChannel(name="sms")

    # Act
    notification, _ = process(Registry([sms]), "sms", "+37060000000")

    # Assert
    assert notification.status is S.DELIVERED
    assert len(sms.calls) == 1


# --- ошибки при создании: неизвестный канал и неверные параметры с указанием поля ---


def test_get_unknown_channel_from_real_registry_lists_available_channels():
    # Arrange
    log_channel, _ = make_log_channel()
    registry = Registry([log_channel, WebhookChannel(FakeSender())])

    # Act / Assert
    with pytest.raises(UnknownChannel) as error:
        registry.get("fax")
    assert error.value.code == "unknown_channel"
    assert error.value.channel == "fax"
    assert error.value.available == ("log", "webhook")


@pytest.mark.parametrize(
    ("channel", "recipient", "message", "fields"),
    [
        ("log", "", "Hello", {"recipient"}),
        ("log", "x" * 256, "Hello", {"recipient"}),
        ("log", "ops-team", "", {"message"}),
        ("log", "", "", {"recipient", "message"}),
        ("webhook", "ftp://example.org", "Hello", {"recipient"}),
        ("webhook", "", "Hello", {"recipient"}),
        ("webhook", URL, "x" * 4097, {"message"}),
        ("webhook", "not a url", "", {"recipient", "message"}),
    ],
)
def test_ensure_valid_with_bad_params_names_the_bad_fields(channel, recipient, message, fields):
    # Arrange
    log_channel, _ = make_log_channel()
    registry = Registry([log_channel, WebhookChannel(FakeSender())])

    # Act / Assert
    with pytest.raises(InvalidParams) as error:
        registry.get(channel).ensure_valid(recipient, message)
    assert error.value.code == "invalid_params"
    assert {item.field for item in error.value.fields} == fields
