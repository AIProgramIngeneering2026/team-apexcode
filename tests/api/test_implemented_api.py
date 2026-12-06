"""Дополнительные проверки API на репозитории в памяти.

Здесь только то, чего нет в соседних файлах: нагрузка параллельным созданием и граница
размера тела запроса. Идемпотентность, формат ошибок и нарушения — в `test_idempotency.py`,
`test_errors.py` и `test_violations.py`.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest

from notify.api.middleware import MAX_BODY_BYTES
from tests.api.helpers import KEY, assert_error, post_notification

THREADS = 8


def test_create_with_same_key_from_many_threads_creates_one_notification(client, repo):
    # Arrange
    def call(_index: int):
        return post_notification(client, key="race")

    # Act
    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        responses = list(pool.map(call, range(THREADS)))

    # Assert
    assert sorted(r.status_code for r in responses) == [200] * (THREADS - 1) + [201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert repo.list(None, 200, 0)[1] == 1


@pytest.mark.parametrize(
    ("size", "status", "code"),
    [
        (MAX_BODY_BYTES, 400, "bad_request"),  # ровно лимит: проходит дальше, но это не JSON
        (MAX_BODY_BYTES + 1, 413, "payload_too_large"),  # на байт больше: отказ до разбора
    ],
    ids=["at-limit", "one-byte-over-limit"],
)
def test_create_with_body_at_size_limit_boundary_returns_expected_status(
    client, repo, size, status, code
):
    # Arrange
    headers = {"Idempotency-Key": KEY, "Content-Type": "application/json"}

    # Act
    response = client.post("/notifications", content=b"x" * size, headers=headers)

    # Assert
    assert_error(response, status, code)
    assert repo.list(None, 10, 0)[1] == 0


def test_list_after_create_with_escaped_unicode_message_returns_message_unchanged(client):
    # Arrange
    message = "я🙂" * 2048

    # Act
    created = post_notification(client, {"channel": "log", "recipient": "ops", "message": message})
    listing = client.get("/notifications")

    # Assert
    assert created.status_code == 201
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["message"] == message
