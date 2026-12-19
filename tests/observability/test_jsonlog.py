"""Формат журнала, настройка из окружения и контекст корреляции."""

import io
import json
import logging

import pytest

from notify.observability import bind, current_context, log_event
from notify.observability.jsonlog import configure_logging, reset_logging


@pytest.fixture
def configured(monkeypatch):
    handlers = []

    def make(**kwargs):
        stream = io.StringIO()
        handlers.append(configure_logging(stream=stream, **kwargs))
        return stream

    yield make
    for handler in handlers:
        reset_logging(handler)


def test_event_is_one_json_line_with_required_fields(configured):
    stream = configured(level="INFO", fmt="json")

    log_event(logging.getLogger("t"), "job.finished", outcome="delivered", error_code=None)

    (line,) = stream.getvalue().splitlines()
    record = json.loads(line)
    assert {"ts", "level", "logger", "event"} <= set(record)
    assert record["outcome"] == "delivered"
    assert "error_code" not in record  # пустые значения не пишутся


def test_non_event_record_is_written_with_message_and_event_log(configured):
    stream = configured()

    logging.getLogger("third.party").warning("hello %s", "world")

    record = json.loads(stream.getvalue())
    assert record["event"] == "log"
    assert (record["message"], record["level"]) == ("hello world", "WARNING")


def test_exception_is_written_as_type_only(configured):
    stream = configured()

    try:
        raise ValueError("token=SECRET")
    except ValueError:
        logging.getLogger("t").exception("failed")

    record = json.loads(stream.getvalue())
    assert record["exc_type"] == "ValueError"
    assert "SECRET" not in stream.getvalue() and "Traceback" not in stream.getvalue()


def test_text_format_is_readable_and_has_same_content(configured):
    stream = configured(fmt="text")

    with bind(correlation_id="c-1"):
        log_event(logging.getLogger("t"), "job.started", job_id="j-1")

    line = stream.getvalue().strip()
    assert "job.started" in line and "job_id=j-1" in line and "correlation_id=c-1" in line


def test_settings_are_read_from_environment(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "warning")
    monkeypatch.setenv("LOG_FORMAT", "text")
    stream = io.StringIO()
    handler = configure_logging(stream=stream)
    try:
        log_event(logging.getLogger("t"), "x.info", logging.INFO)
        log_event(logging.getLogger("t"), "x.warn", logging.WARNING)
    finally:
        reset_logging(handler)
    assert "x.info" not in stream.getvalue() and "x.warn" in stream.getvalue()


@pytest.mark.parametrize("kwargs", [{"level": "LOUD"}, {"fmt": "xml"}], ids=["level", "format"])
def test_invalid_settings_fail_at_startup(kwargs):
    with pytest.raises(ValueError):
        configure_logging(**kwargs)


def test_repeated_configuration_does_not_duplicate_output(configured):
    configured()
    stream = configured()

    log_event(logging.getLogger("t"), "once")

    assert len(stream.getvalue().splitlines()) == 1
    marked = [h for h in logging.getLogger().handlers if getattr(h, "_notify_json_handler", False)]
    assert len(marked) == 1


def test_bind_sets_and_restores_context_and_rejects_unknown_keys():
    with bind(job_id="j-1", correlation_id="c-1"):
        assert current_context() == {"job_id": "j-1", "correlation_id": "c-1"}
        with bind(job_id="j-2"):
            assert current_context()["job_id"] == "j-2"
        assert current_context()["job_id"] == "j-1"
    assert current_context() == {}
    with pytest.raises(ValueError):
        with bind(password="x"):
            pass


def test_explicit_event_fields_override_context(configured):
    stream = configured()

    with bind(correlation_id="from-context"):
        log_event(logging.getLogger("t"), "e", correlation_id="explicit")

    assert json.loads(stream.getvalue())["correlation_id"] == "explicit"
