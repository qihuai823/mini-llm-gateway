"""A mid-stream upstream failure must be reported, not silently truncated."""

from __future__ import annotations

import json

import httpx
import pytest

from app.api import chat_stream
from app.main import app

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


async def test_a_broken_stream_ends_with_an_error_frame(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_relay(*args: object, **kwargs: object):
        yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
        raise ConnectionError("upstream vanished")

    monkeypatch.setattr(chat_stream, "relay", broken_relay)

    headers = {"Authorization": f"Bearer {tenant['token']}"}
    alias = tenant["aliases"]["itest-ok"]
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=headers,
        json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "stream": True},
    ) as response:
        assert response.status_code == 200
        text = "".join([chunk async for chunk in response.aiter_text()])

    payloads = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    assert any("partial" in payload for payload in payloads), "the frames before the failure must survive"

    errors = [json.loads(payload)["error"] for payload in payloads if payload.startswith('{"error"')]
    assert errors, f"expected an error frame, got {payloads}"
    assert errors[0]["code"] == "upstream_error"
    assert errors[0]["request_id"]


async def test_a_broken_stream_does_not_emit_done(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    """[DONE] means success; an aborted stream must not claim it."""

    async def broken_relay(*args: object, **kwargs: object):
        yield b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
        raise ConnectionError("boom")

    from app.api import chat_stream as module

    original = module.relay
    module.relay = broken_relay
    try:
        headers = {"Authorization": f"Bearer {tenant['token']}"}
        alias = tenant["aliases"]["itest-ok"]
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=headers,
            json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "stream": True},
        ) as response:
            text = "".join([chunk async for chunk in response.aiter_text()])
    finally:
        module.relay = original

    assert "[DONE]" not in text
