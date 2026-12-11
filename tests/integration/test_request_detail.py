"""The workbench reads one request's ledger row through the caller's own virtual key."""

from __future__ import annotations

import httpx
import pytest

from app.main import app

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


async def test_request_detail_requires_a_key(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/requests/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


async def test_unknown_request_id_is_a_404_not_a_500(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    response = await client.get(
        "/v1/requests/00000000-0000-0000-0000-000000000000",
        headers={"Authorization": f"Bearer {tenant['token']}"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_a_completed_request_can_be_read_back(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    headers = {"Authorization": f"Bearer {tenant['token']}"}
    aliases = tenant["aliases"]
    chat = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": aliases["itest-ok"], "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )
    assert chat.status_code == 200
    request_id = chat.headers["x-mini-request-id"]

    detail = await client.get(f"/v1/requests/{request_id}", headers=headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "success"
    assert body["cost_micros"] >= 0
    assert body["currency"]
    assert body["input_tokens"] > 0


async def test_a_malformed_request_id_is_handled(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    response = await client.get("/v1/requests/not-a-uuid", headers={"Authorization": f"Bearer {tenant['token']}"})
    assert response.status_code == 404
