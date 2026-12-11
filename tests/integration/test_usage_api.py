"""Tenant-scoped usage aggregation: the gateway spans vendors, a vendor console cannot."""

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


async def test_usage_requires_a_key(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/usage")
    assert response.status_code == 401


async def test_usage_returns_per_vendor_rows(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    headers = {"Authorization": f"Bearer {tenant['token']}"}
    aliases = tenant["aliases"]
    await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": aliases["itest-ok"], "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )

    response = await client.get("/v1/usage", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["requests"] >= 1
    assert body["rows"], "expected at least one vendor row"

    row = body["rows"][0]
    for field in ("provider", "currency", "requests", "input_tokens", "cached_tokens", "output_tokens", "cost_micros"):
        assert field in row
    # Costs are grouped per currency, so a row never mixes units.
    assert row["currency"]


async def test_a_team_only_sees_its_own_usage(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    headers = {"Authorization": f"Bearer {tenant['token']}"}
    response = await client.get("/v1/usage", headers=headers)
    assert response.status_code == 200
    providers = {row["provider"] for row in response.json()["rows"]}
    # The fixture tenant only ever talks to the mock provider; other teams' vendors must not leak.
    assert providers <= {"mock"}
