import pytest

from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.domain.errors import UnknownChannel


def test_get_registered_channel_returns_the_same_instance():
    # Arrange
    channel = LogChannel()
    registry = Registry([channel])

    # Act / Assert
    assert registry.get("log") is channel


def test_get_unknown_channel_raises_unknown_channel_with_available_names():
    # Arrange
    registry = Registry([LogChannel(), WebhookChannel(FakeSender())])

    # Act / Assert
    with pytest.raises(UnknownChannel) as exc:
        registry.get("telegram")
    assert exc.value.code == "unknown_channel"
    assert exc.value.channel == "telegram"
    assert exc.value.available == ("log", "webhook")


def test_get_on_empty_registry_raises_unknown_channel_with_no_available_names():
    # Act / Assert
    with pytest.raises(UnknownChannel) as exc:
        Registry().get("log")
    assert exc.value.available == ()


@pytest.mark.parametrize("log_first", [True, False], ids=["log-first", "webhook-first"])
def test_names_and_list_channels_are_sorted_for_any_registration_order(log_first):
    # Arrange
    channels = [LogChannel(), WebhookChannel(FakeSender())]
    registry = Registry(channels if log_first else channels[::-1])

    # Act
    names = registry.names()
    listed = [channel.name for channel in registry.list_channels()]

    # Assert
    assert names == ("log", "webhook")
    assert listed == ["log", "webhook"]


def test_register_after_construction_makes_channel_available():
    # Arrange
    registry = Registry()

    # Act
    registry.register(LogChannel())

    # Assert
    assert registry.names() == ("log",)


def test_register_duplicate_name_raises_value_error():
    # Arrange
    registry = Registry([LogChannel()])

    # Act / Assert
    with pytest.raises(ValueError):
        registry.register(LogChannel())


def test_constructor_with_duplicate_names_raises_value_error():
    # Act / Assert
    with pytest.raises(ValueError):
        Registry([LogChannel(), LogChannel()])


def test_register_channel_without_name_raises_value_error():
    # Arrange
    class Nameless(LogChannel):
        name = ""

    # Act / Assert
    with pytest.raises(ValueError):
        Registry([Nameless()])
