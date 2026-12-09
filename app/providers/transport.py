from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from app.providers.base import MockBehavior, Timeouts, UpstreamCall, UpstreamTimeout, UpstreamUnavailable
from app.providers.mock import DEFAULT_BODY


@dataclass(frozen=True, slots=True)
class UpstreamResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]


class Transport:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def send(self, call: UpstreamCall, *, timeouts: Timeouts) -> UpstreamResponse:
        if call.mock is not None:
            return await _simulate(call.mock)

        # httpx has no separate TTFB timer, read timeout doubles as the idle timer,
        # and the outer wait_for enforces the total budget.
        request = self._client.build_request("POST", call.url, headers=dict(call.headers), json=dict(call.json_body))
        timeout = httpx.Timeout(
            connect=timeouts.connect_s,
            read=min(timeouts.ttfb_s, timeouts.idle_s),
            write=timeouts.connect_s,
            pool=timeouts.connect_s,
        )
        try:
            async with asyncio.timeout(timeouts.total_s):
                response = await self._client.send(request, timeout=timeout)
                body = await response.aread()
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise UpstreamTimeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(str(exc)) from exc

        return UpstreamResponse(status=response.status_code, body=body, headers=dict(response.headers))


async def _simulate(behavior: MockBehavior) -> UpstreamResponse:
    if behavior.delay_ms:
        await asyncio.sleep(behavior.delay_ms / 1000)
    if behavior.empty_body:
        return UpstreamResponse(status=behavior.status, body=b"", headers={})
    if behavior.invalid_json:
        return UpstreamResponse(status=behavior.status, body=b"{not json", headers={})
    body = json.dumps(DEFAULT_BODY).encode()
    return UpstreamResponse(status=behavior.status, body=body, headers={"content-type": "application/json"})
