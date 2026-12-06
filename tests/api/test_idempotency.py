"""Идемпотентность создания (S2, ADR-0002). Ключи хранятся в БД — это проверяет сквозной тест."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from notify.api.idempotency import request_hash
from tests.api.helpers import KEY, assert_error, post_notification, valid_body


def test_repeat_with_same_key_and_body_returns_200_same_id(client, repo):
    first = post_notification(client)
    assert first.status_code == 201
    second = post_notification(client)
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert repo.list(None, 10, 0)[1] == 1


def test_repeat_returns_current_state_not_initial(client, repo):
    created = post_notification(client).json()
    assert repo.claim(created["id"]) is not None
    claimed = repo.get(created["id"])
    claimed.deliver()
    from datetime import UTC, datetime

    from notify.domain.channel import Attempt

    assert repo.finish(claimed, (Attempt(datetime.now(UTC), 1, True, 200, None),))

    repeat = post_notification(client)
    assert repeat.status_code == 200
    assert repeat.json()["id"] == created["id"]
    assert repeat.json()["status"] == "delivered"


def test_same_key_other_body_returns_409_and_creates_nothing(client, repo):
    assert post_notification(client).status_code == 201
    response = post_notification(client, valid_body(message="другое"))
    assert_error(response, 409, "idempotency_key_conflict")
    assert repo.list(None, 10, 0)[1] == 1


@pytest.mark.parametrize("field", ["channel", "recipient", "message"])
def test_same_key_with_any_changed_field_returns_409(client, field):
    assert post_notification(client).status_code == 201
    changes = {
        "channel": {"channel": "log", "recipient": "ops"},
        "recipient": {"recipient": "https://other.example/hook"},
        "message": {"message": "изменено"},
    }[field]
    body = valid_body(**changes)
    response = post_notification(client, body)
    assert_error(response, 409, "idempotency_key_conflict")


def test_field_order_and_formatting_do_not_change_hash(client):
    """Другой порядок полей, пробелы, \\uXXXX вместо UTF-8 → 200, а не 409."""
    raw = '{"message":"Готово","channel":"webhook","recipient":"https://example.org/hook"}'
    first = client.post(
        "/notifications",
        content=raw.encode("utf-8"),
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )
    assert first.status_code == 201, first.text

    escaped = json.dumps(
        {"channel": "webhook", "recipient": "https://example.org/hook", "message": "Готово"}
    ).encode("ascii")  # \uXXXX вместо UTF-8
    second = client.post(
        "/notifications",
        content=escaped,
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]


def test_request_hash_is_sha256_of_canonical_json():
    digest = request_hash("webhook", "https://example.org/hook", "Готово")
    canonical = json.dumps(
        {"channel": "webhook", "recipient": "https://example.org/hook", "message": "Готово"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert digest == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    # порядок аргументов не важен по смыслу, но сигнатура фиксирована
    assert request_hash("log", "ops", "hi") == request_hash("log", "ops", "hi")
    assert request_hash("log", "ops", "hi") != request_hash("log", "ops", "HI")


def test_invalid_request_does_not_occupy_the_key(client, repo):
    bad = post_notification(client, valid_body(message=""))
    assert_error(bad, 422, "invalid_params")
    assert repo.list(None, 10, 0)[1] == 0

    good = post_notification(client)
    assert good.status_code == 201
    assert repo.list(None, 10, 0)[1] == 1


def test_two_parallel_identical_requests_make_one_notification(client, repo):
    """Н47 на уровне API: потоки, статусы {201, 200}, одинаковый id, одна запись."""

    def call(_index: int):
        return post_notification(client)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(call, range(2)))

    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 201]
    ids = {r.json()["id"] for r in results}
    assert len(ids) == 1
    assert repo.list(None, 10, 0)[1] == 1