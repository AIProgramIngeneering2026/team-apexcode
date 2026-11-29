"""`Idempotency-Key` и отпечаток тела (ADR-0002, п. 1–2)."""

import hashlib
import json
from notify.api.errors import ApiError


def validate_key(raw: str | None) -> str:
    if raw is None or raw == "":
        raise ApiError("missing_idempotency_key", "Header Idempotency-Key is required", {"header": "Idempotency-Key"})
    if len(raw) > 255 or any(ord(ch) < 0x21 or ord(ch) > 0x7e for ch in raw):
        raise ApiError("invalid_params", "Request parameters are invalid", {"fields": [{"field": "Idempotency-Key", "problem": "must contain 1..255 visible ASCII characters"}]})
    return raw


def request_hash(channel: str, recipient: str, message: str) -> str:
    payload = json.dumps({"channel": channel, "recipient": recipient, "message": message}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
