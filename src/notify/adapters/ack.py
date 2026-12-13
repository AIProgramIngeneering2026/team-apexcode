"""Проверка тела подтверждения webhook."""

import json


def check_ack_body(body: bytes, notification_id: str) -> bool:
    """True только для JSON-подтверждения именно этого уведомления."""
    try:
        data = json.loads(body)
    except Exception:
        return False
    return (
        isinstance(data, dict)
        and data.get("accepted") is True
        and data.get("notification_id") == notification_id
    )
