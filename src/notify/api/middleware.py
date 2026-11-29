"""ASGI-middleware: ограничение размера тела и `X-Correlation-ID`.

Пишите чистые ASGI-классы (`__call__(scope, receive, send)`), а не `BaseHTTPMiddleware`:
тело нужно проверять до разбора JSON и без чтения всего потока в память.
"""

from uuid import uuid4

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from notify.api.errors import error_body

MAX_BODY_BYTES = 64 * 1024  # 64 КиБ (S5, К7): рассчитано на 4096 символов в формате \uXXXX


class CorrelationIdMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        raw = headers.get(b"x-correlation-id", b"").decode("latin-1")
        valid = 1 <= len(raw) <= 128 and all(0x21 <= ord(c) <= 0x7E for c in raw)
        correlation_id = raw if valid else uuid4().hex
        scope.setdefault("state", {})["correlation_id"] = correlation_id

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                response_headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"x-correlation-id"
                ]
                response_headers.append(
                    (b"x-correlation-id", correlation_id.encode("ascii"))
                )
                message = dict(message)
                message["headers"] = response_headers
            await send(message)

        await self.app(scope, receive, send_with_id)


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        too_large = False
        if content_length:
            try:
                too_large = int(content_length) > self.max_bytes
            except ValueError:
                too_large = False

        buffered = []
        total = 0
        if not too_large:
            while True:
                message = await receive()
                buffered.append(message)
                if message["type"] != "http.request":
                    break
                total += len(message.get("body", b""))
                if total > self.max_bytes:
                    too_large = True
                    break
                if not message.get("more_body", False):
                    break

        if too_large:
            correlation_id = scope.get("state", {}).get("correlation_id", "")
            response = JSONResponse(
                error_body(
                    "payload_too_large",
                    f"Request body must not exceed {self.max_bytes} bytes",
                    {"max_bytes": self.max_bytes},
                    correlation_id,
                ),
                status_code=413,
            )
            await response(scope, receive, send)
            return

        queue = list(buffered)

        async def replay():
            if queue:
                return queue.pop(0)
            return await receive()

        await self.app(scope, replay, send)
