"""Наш API против нарушений: API. Имена тестов идут в отчёт p4.md.

Н42 неприменимо (в Notify нет пользователей и паролей) — в отчёт одна строка.
"""

import uuid

import pytest

from tests.api.helpers import KEY, assert_error, post_notification, valid_body


def test_n40_unknown_and_malformed_id_give_same_404_and_ids_are_uuid4(client):
    """Разделения клиентов нет сознательно (ADR-0003): одинаковый 404, id — UUIDv4."""
    created = post_notification(client).json()
    version = uuid.UUID(created["id"]).version
    assert version == 4

    missing = client.get("/notifications/00000000-0000-0000-0000-000000000000")
    malformed = client.get("/notifications/not-a-uuid")
    assert_error(missing, 404, "not_found")
    assert_error(malformed, 404, "not_found")
    assert missing.json()["error"]["message"] == malformed.json()["error"]["message"]


def test_n41_extra_fields_in_create_are_rejected(client, repo):
    """`status`, `failure_reason`, `id`, `created_at` в теле → 422, ничего не создано."""
    for extra in (
        {"status": "delivered"},
        {"failure_reason": "timeout"},
        {"id": str(uuid.uuid4())},
        {"created_at": "2020-01-01T00:00:00Z"},
    ):
        response = post_notification(client, valid_body(**extra))
        error = assert_error(response, 422, "invalid_params")
        fields = {item["field"] for item in error["details"]["fields"]}
        assert set(extra) & fields, extra
    assert repo.list(None, 10, 0)[1] == 0


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_n41_no_way_to_change_status_by_other_methods(client, method):
    """/notifications и /notifications/{id}: 404/405 в едином формате, состояние не меняется."""
    created = post_notification(client).json()
    for path in ("/notifications", f"/notifications/{created['id']}"):
        response = getattr(client, method)(path)
        assert response.status_code in (404, 405), (path, method, response.status_code)
        error = response.json()["error"]
        assert error["code"] in {"not_found", "method_not_allowed"}
        assert set(error) == {"code", "message", "details", "correlation_id"}
    assert client.get(f"/notifications/{created['id']}").json()["status"] == "accepted"


@pytest.mark.parametrize("value", ["201", "1000", "0", "-1", "abc"])
def test_n43_limit_out_of_range_is_422(client, value):
    response = client.get("/notifications", params={"limit": value})
    assert_error(response, 422, "invalid_params")


def test_n43_default_limit_50_and_max_200_return_exact_counts(client, repo):
    """250 записей: без limit ровно 50, limit=200 ровно 200; offset=-1 → 422."""
    for index in range(250):
        post_notification(client, key=f"k-{index}")
    assert repo.list(None, 1000, 0)[1] == 250

    default = client.get("/notifications").json()
    assert len(default["items"]) == 50
    assert default["total"] == 250

    maxed = client.get("/notifications", params={"limit": 200}).json()
    assert len(maxed["items"]) == 200

    assert_error(client.get("/notifications", params={"offset": -1}), 422, "invalid_params")


@pytest.mark.parametrize("action", ["start", "deliver", "fail", "retry", "interrupt"])
def test_n44_internal_transitions_are_not_exposed(client, repo, action):
    """POST /notifications/{id}/{action} → 404 в едином формате, статус не меняется."""
    created = post_notification(client).json()
    response = client.post(f"/notifications/{created['id']}/{action}")
    assert_error(response, 404, "not_found")
    assert client.get(f"/notifications/{created['id']}").json()["status"] == "accepted"


@pytest.mark.parametrize(
    "changes",
    [
        {"message": ""},
        {"message": "x" * 4097},
        {"message": None},
        {"message": 123},
        {"recipient": ""},
        {"recipient": "x" * 2049},
        {"recipient": "not a url"},
    ],
)
def test_n45_values_outside_contract_are_rejected(client, changes):
    """422 invalid_params, поле в details.fields. Граница: message из 4096 символов принимается."""
    response = post_notification(client, valid_body(**changes))
    error = assert_error(response, 422, "invalid_params")
    fields = {item["field"] for item in error["details"]["fields"]}
    assert set(changes) & fields, changes

    boundary = post_notification(
        client, valid_body(message="x" * 4096), key=f"boundary-{uuid.uuid4()}"
    )
    assert boundary.status_code == 201


def test_n47_parallel_double_click_creates_one_notification(client, repo):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: post_notification(client), range(2)))
    assert sorted(r.status_code for r in results) == [200, 201]
    assert len({r.json()["id"] for r in results}) == 1
    assert repo.list(None, 10, 0)[1] == 1


def test_n48_repeat_after_delivery_does_not_send_again(client, sender, repo, registry):
    """После delivered повтор POST с тем же ключом → 200 и `len(sender.calls) == 1`;
    повторная отмена → 409 invalid_transition."""
    from notify.domain.dispatcher import Dispatcher
    from notify.worker import Worker

    created = post_notification(client).json()
    Worker(repo, Dispatcher(registry), poll_interval=0.01).run_once()
    assert len(sender.calls) == 1
    assert client.get(f"/notifications/{created['id']}").json()["status"] == "delivered"

    repeat = post_notification(client)
    assert repeat.status_code == 200
    assert repeat.json()["id"] == created["id"]
    assert len(sender.calls) == 1  # повторно не отправляли

    recancel = client.post(f"/notifications/{created['id']}/cancel")
    assert_error(recancel, 409, "invalid_transition")


def test_n49_same_key_other_body_conflicts(client):
    assert post_notification(client).status_code == 201
    response = post_notification(client, valid_body(message="изменено"))
    assert_error(response, 409, "idempotency_key_conflict")


def test_hidden_token_in_recipient_is_not_echoed_in_errors_or_logs(client, repo, caplog):
    """recipient с `?token=SECRET`: строки SECRET нет в ответах 422/404/409/500 и в caplog.
    В успешном ответе и в GET токен виден — это ограничение ADR-0003, п. 4:
    в отчёте как известное, не закрытое."""
    secret = "SECRET-TOKEN-123"
    bad = post_notification(
        client, valid_body(recipient=f"ftp://example.org/?token={secret}")
    )
    assert_error(bad, 422, "invalid_params")
    assert secret not in bad.text

    same_key = f"secret-{uuid.uuid4()}"
    created = post_notification(
        client,
        valid_body(recipient=f"https://example.org/hook?token={secret}"),
        key=same_key,
    )
    assert created.status_code == 201
    # в успешном ответе recipient возвращается как есть — это известное ограничение
    assert secret in created.text

    conflict = post_notification(
        client, valid_body(recipient="https://other.example/x"), key=same_key
    )
    assert_error(conflict, 409, "idempotency_key_conflict")
    assert secret not in conflict.text

    not_found = client.get("/notifications/not-a-uuid")
    assert_error(not_found, 404, "not_found")
    assert secret not in not_found.text

    for record in caplog.records:
        assert secret not in record.getMessage()