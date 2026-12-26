"""Контракт `docs/api/openapi.yaml` совпадает с кодом (практика 4, п. 1)."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema.validators import validator_for

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "api" / "openapi.yaml"


@pytest.fixture(scope="module")
def contract():
    with CONTRACT_PATH.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _operations(schema: dict) -> set[tuple[str, str]]:
    result = set()
    for path, item in schema.get("paths", {}).items():
        for method in item:
            if method.lower() in {"get", "post", "put", "patch", "delete", "head", "options"}:
                result.add((path, method.lower()))
    return result


def _openapi_to_jsonschema(node: Any) -> Any:
    """OpenAPI 3.0 `nullable: true` → JSON Schema `type: [<type>, "null"]` (рекурсивно)."""
    if isinstance(node, list):
        return [_openapi_to_jsonschema(item) for item in node]
    if not isinstance(node, dict):
        return node
    result = {key: _openapi_to_jsonschema(value) for key, value in node.items()}
    if result.pop("nullable", False):
        type_value = result.get("type")
        if isinstance(type_value, str):
            result["type"] = [type_value, "null"]
        elif isinstance(type_value, list) and "null" not in type_value:
            result["type"] = [*type_value, "null"]
        else:
            # нет type, но nullable — допускаем null через anyOf с исходной схемой
            result.setdefault("anyOf", []).append({"type": "null"})
    return result


def _validate_against(contract: dict, schema_name: str, instance: Any) -> None:
    """Валидирует instance против components.schemas[schema_name] (резолв $ref по контракту)."""
    root = _openapi_to_jsonschema(dict(contract))
    root["$ref"] = f"#/components/schemas/{schema_name}"
    validator_cls = validator_for(root)
    validator = validator_cls(root)
    validator.validate(instance)


def test_every_path_and_method_from_contract_exists_in_app(client, contract):
    """Для каждой пары (путь, метод) из файла запрос не даёт 404/405 «не найдено»."""
    documented = _operations(contract)
    implemented = _operations(client.app.openapi())
    missing = documented - implemented
    assert not missing, f"в приложении нет операций из контракта: {sorted(missing)}"


def test_app_has_no_undocumented_operations(client, contract):
    """Пути из `app.openapi()` ⊆ путям файла (нет эндпоинтов вне контракта; Н44)."""
    documented = _operations(contract)
    implemented = _operations(client.app.openapi())
    extra = implemented - documented
    assert not extra, f"в приложении есть операции вне контракта: {sorted(extra)}"


def test_contract_version_matches_app_version(client, contract):
    """`info.version` в файле равен версии приложения."""
    assert contract["info"]["version"] == client.app.version


def test_documented_status_codes_are_reproducible(client, contract):
    """Для каждого кода ответа из файла (201, 200, 400, 404, 409, 413, 422, 500)
    есть запрос, который его даёт; ответы валидны по схемам из файла."""
    base = {"channel": "webhook", "recipient": "https://example.org/hook", "message": "ok"}
    key = {"Idempotency-Key": "contract-key"}

    created = client.post("/notifications", json=base, headers=key)
    assert created.status_code == 201
    _validate_against(contract, "Notification", created.json())

    repeat = client.post("/notifications", json=base, headers=key)
    assert repeat.status_code == 200
    _validate_against(contract, "Notification", repeat.json())

    bad_json = client.post(
        "/notifications", content=b"{", headers={**key, "Content-Type": "application/json"}
    )
    assert bad_json.status_code == 400
    _validate_against(contract, "Error", bad_json.json())

    missing_key = client.post("/notifications", json=base)
    assert missing_key.status_code == 400
    _validate_against(contract, "Error", missing_key.json())

    not_found = client.get("/notifications/00000000-0000-0000-0000-000000000000")
    assert not_found.status_code == 404
    _validate_against(contract, "Error", not_found.json())

    conflict = client.post("/notifications", json={**base, "message": "другое"}, headers=key)
    assert conflict.status_code == 409
    _validate_against(contract, "Error", conflict.json())

    too_large = client.post(
        "/notifications",
        json={**base, "message": "x" * 70000},
        headers={"Idempotency-Key": "big"},
    )
    assert too_large.status_code == 413
    _validate_against(contract, "Error", too_large.json())

    invalid = client.post(
        "/notifications", json={**base, "message": ""}, headers={"Idempotency-Key": "bad"}
    )
    assert invalid.status_code == 422
    _validate_against(contract, "Error", invalid.json())

def test_advice_and_decision_success_and_error_responses_match_schemas(
    client, contract, repo, advice_service
):
    from tests.storage.helpers import to_state

    notification_id = to_state(repo, "failed")
    created = client.post(f"/notifications/{notification_id}/advice")
    assert created.status_code == 201
    _validate_against(contract, "Advice", created.json())
    replay = client.post(f"/notifications/{notification_id}/advice")
    assert replay.status_code == 200
    _validate_against(contract, "Advice", replay.json())

    aid = created.json()["id"]
    decision = client.post(f"/advice/{aid}/decision", json={"decision":"accepted", "comment":"ok"})
    assert decision.status_code == 201
    _validate_against(contract, "Advice", decision.json())
    decision_replay = client.post(
        f"/advice/{aid}/decision", json={"decision": "accepted", "comment": "ok"}
    )
    assert decision_replay.status_code == 200
    _validate_against(contract, "Advice", decision_replay.json())
    conflict = client.post(
        f"/advice/{aid}/decision", json={"decision": "rejected", "comment": "other"}
    )
    assert conflict.status_code == 409
    _validate_against(contract, "Error", conflict.json())


def test_advisor_invalid_response_error_matches_openapi_schema(
    client, contract, repo, advice_service
):
    from notify.adapters.mock_advisor import MockAdvisor
    from tests.storage.helpers import to_state

    notification_id = to_state(repo, "failed")
    advice_service._advisor = MockAdvisor(script=[{"action":"check_delivery", "reason":"x",
        "evidence":[{"field":"failure_reason", "value":"invented"}], "confidence":0.8}])
    response = client.post(f"/notifications/{notification_id}/advice")
    assert response.status_code == 502
    _validate_against(contract, "Error", response.json())
