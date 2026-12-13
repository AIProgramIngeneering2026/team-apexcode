"""HTTPX-адаптер с ограниченными повторами и проверкой ответа."""

import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

from notify.channels.http_sender import HttpSendResult
from notify.domain.channel import Attempt
from notify.domain.failure import FailureReason

BodyCheck = Callable[[bytes, str], bool]


class HttpxSender:
    def __init__(
        self,
        *,
        timeout: float = 5.0,
        total_deadline: float = 17.0,
        max_attempts: int = 3,
        retry_delay: float = 1.0,
        body_check: BodyCheck | None = None,
    ) -> None:
        self.timeout = timeout
        self.total_deadline = total_deadline
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay
        self.body_check = body_check

    def send(self, url: str, json_body: dict[str, str], headers: dict[str, str]) -> HttpSendResult:
        attempts: list[Attempt] = []
        started_total = time.monotonic()
        for index in range(self.max_attempts):
            started = datetime.now(UTC)
            attempt_started = time.monotonic()
            status: int | None = None
            reason: FailureReason | None = None
            ok = False
            try:
                remaining = self.total_deadline - (time.monotonic() - started_total)
                if remaining <= 0:
                    raise httpx.TimeoutException("total deadline exceeded")
                with httpx.Client(timeout=min(self.timeout, remaining)) as client:
                    with client.stream("POST", url, json=json_body, headers=headers) as response:
                        status = response.status_code
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            body.extend(chunk)
                            if len(body) > 65536:
                                break
                        content_type = (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                        )
                        echoed_id = response.headers.get("x-notification-id")
                        expected_id = headers.get("X-Notification-Id")
                        valid_headers = (
                            content_type == "application/json" and echoed_id == expected_id
                        )
                        if not 200 <= status <= 599 or not valid_headers:
                            reason = FailureReason.BAD_RESPONSE
                        elif 300 <= status < 500:
                            reason = FailureReason.REJECTED_BY_RECEIVER
                        elif status >= 500:
                            reason = FailureReason.RECEIVER_ERROR
                        else:
                            valid_body = len(body) <= 65536
                            if self.body_check is not None:
                                valid_body = valid_body and self.body_check(
                                    bytes(body), expected_id or ""
                                )
                            if valid_body:
                                ok = True
                            else:
                                reason = FailureReason.BAD_RESPONSE
            except httpx.TimeoutException:
                reason = FailureReason.TIMEOUT
            except (httpx.HTTPError, OSError, ValueError):
                reason = FailureReason.BAD_RESPONSE

            duration_ms = max(0, int((time.monotonic() - attempt_started) * 1000))
            attempts.append(
                Attempt(started, duration_ms, ok, status, None if ok else reason)
            )
            if ok or reason is FailureReason.REJECTED_BY_RECEIVER:
                break
            if index + 1 >= self.max_attempts:
                break
            remaining = self.total_deadline - (time.monotonic() - started_total)
            if remaining <= 0:
                break
            if self.retry_delay:
                time.sleep(min(self.retry_delay, remaining))
        return HttpSendResult(tuple(attempts))
