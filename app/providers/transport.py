from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.providers.base import MockBehavior, Timeouts, UpstreamCall, UpstreamTimeout, UpstreamUnavailable
from app.providers.mock import DEFAULT_BODY, stream_frames


@dataclass(frozen=True, slots=True)
class UpstreamResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]


@dataclass(slots=True)
class UpstreamStream:
    status: int
    headers: Mapping[str, str]
    chunks: AsyncIterator[str]
    close: Callable[[], Awaitable[None]]
    body: bytes = b""


def build_http_timeout(timeouts: Timeouts) -> httpx.Timeout:
    # httpx has no separate TTFB timer, read timeout doubles as the idle timer,
    # and the caller's total budget is enforced separately.
    return httpx.Timeout(
        connect=timeouts.connect_s,
        read=min(timeouts.ttfb_s, timeouts.idle_s),
        write=timeouts.connect_s,
        pool=timeouts.connect_s,
    )


class Transport:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def send(self, call: UpstreamCall, *, timeouts: Timeouts) -> UpstreamResponse:
        if call.mock is not None:
            return await _simulate(call.mock)

        request = self._client.build_request(
            "POST",
            call.url,
            headers=dict(call.headers),
            json=dict(call.json_body),
            timeout=build_http_timeout(timeouts),
        )
        try:
            async with asyncio.timeout(timeouts.total_s):
                response = await self._client.send(request)
                body = await response.aread()
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise UpstreamTimeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(str(exc)) from exc

        return UpstreamResponse(status=response.status_code, body=body, headers=dict(response.headers))

    async def open_stream(self, call: UpstreamCall, *, timeouts: Timeouts) -> UpstreamStream:
        if call.mock is not None:
            return _simulate_stream(call.mock)

        request = self._client.build_request(
            "POST",
            call.url,
            headers=dict(call.headers),
            json=dict(call.json_body),
            timeout=build_http_timeout(timeouts),
        )
        try:
            response = await self._client.send(request, stream=True)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise UpstreamTimeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(str(exc)) from exc

        if response.status_code != 200:
            body = await response.aread()
            await response.aclose()
            return UpstreamStream(
                status=response.status_code,
                headers=dict(response.headers),
                chunks=empty_chunks(),
                close=noop,
                body=body,
            )

        return UpstreamStream(
            status=response.status_code,
            headers=dict(response.headers),
            chunks=response.aiter_text(),
            close=response.aclose,
        )


async def empty_chunks() -> AsyncIterator[str]:
    return
    yield ""


async def noop() -> None:
    return None


async def _simulate(behavior: MockBehavior) -> UpstreamResponse:
    if behavior.delay_ms:
        await asyncio.sleep(behavior.delay_ms / 1000)
    if behavior.empty_body:
        return UpstreamResponse(status=behavior.status, body=b"", headers={})
    if behavior.invalid_json:
        return UpstreamResponse(status=behavior.status, body=b"{not json", headers={})
    payload = dict(DEFAULT_BODY)
    if behavior.drop_usage:
        payload.pop("usage", None)
    return UpstreamResponse(status=behavior.status, body=json.dumps(payload).encode(), headers={"x-mock": "1"})


def _simulate_stream(behavior: MockBehavior) -> UpstreamStream:
    if behavior.status != 200:
        body = json.dumps({"error": {"message": f"mock upstream returned {behavior.status}"}}).encode()
        return UpstreamStream(status=behavior.status, headers={}, chunks=empty_chunks(), close=noop, body=body)

    frames = stream_frames(behavior.delay_ms, include_usage=not behavior.drop_usage)

    async def generator() -> AsyncIterator[str]:
        for frame in frames:
            if behavior.delay_ms:
                await asyncio.sleep(behavior.delay_ms / 2000)
            yield frame

    return UpstreamStream(status=200, headers={"x-mock": "1"}, chunks=generator(), close=noop)


def sse_frame(payload: dict[str, Any] | str) -> str:
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return f"data: {body}\n\n"
