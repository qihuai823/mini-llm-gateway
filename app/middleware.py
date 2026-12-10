from __future__ import annotations

import time
import uuid
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import metrics
from app.config import get_settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event, request_id_var

REQUEST_ID_HEADER = "x-request-id"
RESPONSE_ID_HEADER = b"x-mini-request-id"


class PayloadTooLarge(Exception):
    pass


def _request_id_of(headers: Headers) -> uuid.UUID:
    # Client supplied ids are not adopted: the ledger keys on this value, so letting
    # a caller pick it would let them collide with, or suppress, someone else's row.
    return uuid.uuid4()


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        request_id = _request_id_of(headers)
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id.hex)
        started = time.perf_counter()

        declared_length = headers.get("content-length")
        max_bytes = get_settings().request_max_bytes
        if declared_length is not None and declared_length.isdigit() and int(declared_length) > max_bytes:
            error = GatewayError(ErrorCode.payload_too_large, f"request body exceeds {max_bytes} bytes")
            await _send_error(send, error, request_id.hex)
            log_event("request.rejected", code=error.code.value)
            request_id_var.reset(token)
            return

        status_holder: dict[str, Any] = {"status": 0}
        received = [0]

        async def guarded_receive() -> Message:
            # Content-Length is advisory: chunked requests declare nothing, so the real guard is here.
            message = await receive()
            if message["type"] == "http.request":
                received[0] += len(message.get("body") or b"")
                if received[0] > max_bytes:
                    raise PayloadTooLarge
            return message

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                MutableHeaders(scope=message).append(RESPONSE_ID_HEADER.decode(), request_id.hex)
            await send(message)

        try:
            await self.app(scope, guarded_receive, send_with_id)
        except PayloadTooLarge:
            if status_holder["status"] == 0:
                error = GatewayError(ErrorCode.payload_too_large, f"request body exceeds {max_bytes} bytes")
                await _send_error(send, error, request_id.hex)
                log_event("request.rejected", code=error.code.value)
        finally:
            duration_s = time.perf_counter() - started
            route = metrics.route_of(str(scope.get("path", "")))
            metrics.request_total.labels(route=route, status=str(status_holder["status"])).inc()
            metrics.request_duration.labels(route=route).observe(duration_s)
            log_event(
                "request.completed",
                method=scope.get("method"),
                path=scope.get("path"),
                status=status_holder["status"],
                duration_ms=round(duration_s * 1000, 2),
            )
            request_id_var.reset(token)


async def _send_error(send: Send, error: GatewayError, request_id: str) -> None:
    import json

    body = json.dumps(error.to_body(request_id)).encode()
    await send(
        {
            "type": "http.response.start",
            "status": error.http_status,
            "headers": [(b"content-type", b"application/json"), (RESPONSE_ID_HEADER, request_id.encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})
