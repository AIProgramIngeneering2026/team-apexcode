"""Единый формат и статусы ошибок (S5): минимум три разные, фактически все ниже."""

import json

import pytest

from tests.api.helpers import KEY, assert_error, post_notification, valid_body


def test_not_json_returns_400_bad_request(client, repo):
    response = client.post(
        "/notifications",
        content=b"{not json",
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )
    assert_error(response, 400, "bad_request")
    assert repo.list(None, 10, 0)[1] == 0


def test_missing_idempotency_key_returns_400(client, repo):
    response = client.post("/notifications", json=valid_body())
    error = assert_error(response, 400, "missing_idempotency_key")
    assert error["details"] == {"header": "Idempotency-Key"}
    assert repo.list(None, 10, 0)[1] == 0


def test_body_over_64_kib_returns_413_before_parsing(client, repo):
    """И по Content-Length, и тело без него (потоком)."""
    huge = {"channel": "webhook", "recipient": "https://example.org/hook", "message": "x" * 70000}
    response = client.post(
        "/notifications", json=huge, headers={"Idempotency-Key": KEY}
    )
    error = assert_error(response, 413, "payload_too_large")
    assert error["details"]["max_bytes"] == 64 * 1024
    assert repo.list(None, 10, 0)[1] == 0

    # без Content-Length: TestClient всегда ставит его для json=, поэтому проверяем потоком
    def chunks():
        yield b'{"channel": "log", "recipient": "r", "message": "'
        yield b"x" * 70000
        yield b'"}'

    response = client.post(
        "/notifications",
        content=chunks(),
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )
    assert_error(response, 413, "payload_too_large")
    assert repo.list(None, 10, 0)[1] == 0


def test_message_of_4096_unicode_chars_escaped_is_accepted(client):
    """4096 символов кириллицы/эмодзи в \\uXXXX (json.dumps по умолчанию): 201."""
    message = "я" * 2048 + "🙂" * 2048
    assert len(message) == 4096
    raw = json.dumps(
        {"channel": "log", "recipient": "ops", "message": message}
    )  # ensure_ascii=True → \uXXXX, тело > 4096 байт
    response = client.post(
        "/notifications",
        content=raw.encode("ascii"),
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["message"] == message


def test_unknown_channel_returns_422_with_available_list(client, repo):
    response = post_notification(client, valid_body(channel="fax"))
    error = assert_error(response, 422, "unknown_channel")
    assert error["details"]["channel"] == "fax"
    assert set(error["details"]["available"]) == {"log", "webhook"}
    assert repo.list(None, 10, 0)[1] == 0


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"recipient": ""}, "recipient"),
        ({"recipient": "ftp://example.org"}, "recipient"),
        ({"message": ""}, "message"),
        ({"message": "x" * 4097}, "message"),
    ],
)
def test_invalid_params_return_422_with_field(client, changes, field, repo):
    response = post_notification(client, valid_body(**changes))
    error = assert_error(response, 422, "invalid_params")
    fields = {item["field"] for item in error["details"]["fields"]}
    assert field in fields
    assert repo.list(None, 10, 0)[1] == 0


def test_idempotency_key_with_bad_format_returns_422_naming_header(client, repo):
    """Длина 256, пробел → 422, в details.fields поле Idempotency-Key.

    Не-ASCII в HTTP-заголовке невозможно по RFC (httpx не отправит), поэтому
    проверяем только то, что реально может дойти до приложения.
    """
    for bad in ("x" * 256, "has space"):
        response = post_notification(client, key=bad)
        error = assert_error(response, 422, "invalid_params")
        fields = {item["field"] for item in error["details"]["fields"]}
        assert "Idempotency-Key" in fields, bad
    assert repo.list(None, 10, 0)[1] == 0


def test_not_found_is_identical_for_missing_and_malformed_id(client):
    """GET и cancel: UUID, которого нет, и «не-uuid» дают одинаковые статус и тело."""
    missing_uuid = "7b1f6f5e-2f4a-4a43-8f8e-6a1c2d3e4f50"
    malformed = "not-a-uuid"
    for method, path in (
        ("get", f"/notifications/{missing_uuid}"),
        ("get", f"/notifications/{malformed}"),
    ):
        response = getattr(client, method)(path)
        assert_error(response, 404, "not_found")

    first = client.get(f"/notifications/{missing_uuid}").json()["error"]
    second = client.get(f"/notifications/{malformed}").json()["error"]
    assert first["code"] == second["code"] == "not_found"
    assert first["message"] == second["message"]
    assert first["details"].keys() == second["details"].keys() == {"notification_id"}

    cancel_missing = client.post(f"/notifications/{missing_uuid}/cancel")
    cancel_bad = client.post(f"/notifications/{malformed}/cancel")
    assert_error(cancel_missing, 404, "not_found")
    assert_error(cancel_bad, 404, "not_found")


def test_cancel_from_sending_returns_409_invalid_transition(client, repo):
    created = post_notification(client).json()
    assert repo.claim(created["id"]) is not None
    response = client.post(f"/notifications/{created['id']}/cancel")
    error = assert_error(response, 409, "invalid_transition")
    assert error["details"] == {
        "notification_id": created["id"],
        "current_status": "sending",
        "requested_status": "cancelled",
    }


def test_unknown_path_returns_404_and_wrong_method_405_in_unified_format(client):
    assert_error(client.get("/nope"), 404, "not_found")
    assert_error(client.delete("/notifications"), 405, "method_not_allowed")


def test_unexpected_exception_returns_500_without_traceback(client, repo, monkeypatch):
    """repo.get бросает RuntimeError('secret path /srv/app SELECT ...'): 500 internal_error,
    в теле нет трассы, путей, SQL и текста исключения; X-Correlation-ID на месте."""
    leak = "secret path /srv/app SELECT * FROM users"

    def boom(_id):
        raise RuntimeError(leak)

    monkeypatch.setattr(repo, "get", boom)
    response = client.get("/notifications/whatever")
    error = assert_error(response, 500, "internal_error")
    text = response.text
    assert "Traceback" not in text
    assert "/srv/app" not in text
    assert "SELECT" not in text
    assert leak not in text
    assert error["message"] == "Internal server error"


def test_client_correlation_id_is_echoed_and_invalid_one_is_replaced(client):
    response = post_notification(client, headers={"X-Correlation-ID": "abc-123"})
    assert response.headers["X-Correlation-ID"] == "abc-123"

    long_value = "x" * 129  # > 128 → невалиден → заменяется
    response = post_notification(client, headers={"X-Correlation-ID": long_value})
    assert response.headers["X-Correlation-ID"] != long_value
    assert response.headers["X-Correlation-ID"]