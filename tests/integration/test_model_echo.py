"""The response must echo the requested alias, not the vendor's model name."""

from __future__ import annotations

import json

import httpx
import pytest

from app.api.chat import reset_key_cache
from app.main import app

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


async def test_non_stream_response_echoes_the_alias(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    headers = {"Authorization": f"Bearer {tenant['token']}"}
    alias = tenant["aliases"]["itest-ok"]

    response = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )

    assert response.status_code == 200
    # The mock upstream answers with model="mock"; the caller must see its own alias instead.
    assert response.json()["model"] == alias
    reset_key_cache()


async def test_stream_frames_echo_the_alias(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    headers = {"Authorization": f"Bearer {tenant['token']}"}
    alias = tenant["aliases"]["itest-ok"]

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=headers,
        json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8, "stream": True},
    ) as response:
        assert response.status_code == 200
        text = "".join([chunk async for chunk in response.aiter_text()])

    models = set()
    saw_done = False
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            saw_done = True
            continue
        event = json.loads(payload)
        if "model" in event:
            models.add(event["model"])

    assert models == {alias}
    assert saw_done, "the stream must still terminate with [DONE]"
