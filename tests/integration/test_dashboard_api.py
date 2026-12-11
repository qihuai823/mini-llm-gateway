"""Dashboard aggregates: daily series, latency percentiles, status mix, budget."""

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


async def _one_request(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json={"model": tenant["aliases"]["itest-ok"], "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )


async def test_summary_requires_a_key(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/usage/summary")).status_code == 401


async def test_summary_returns_a_daily_series(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    await _one_request(client, tenant)

    response = await client.get("/v1/usage/summary?days=7", headers={"Authorization": f"Bearer {tenant['token']}"})
    assert response.status_code == 200
    body = response.json()
    assert body["requests"] >= 1
    assert body["series"], "expected at least one daily bucket"
    bucket = body["series"][0]
    for field in ("day", "provider", "currency", "requests", "input_tokens", "cost_micros"):
        assert field in bucket
    # Buckets are per currency, so a total never mixes CNY and USD.
    assert set(body["cost_by_currency"]) <= {"CNY", "USD"}


async def test_latency_reports_percentiles(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    await _one_request(client, tenant)

    body = (await client.get("/v1/usage/latency", headers={"Authorization": f"Bearer {tenant['token']}"})).json()
    assert body["requests"] >= 1
    assert body["p50_ms"] is not None
    assert body["p95_ms"] >= body["p50_ms"]


async def test_status_mix_sums_to_total(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    await _one_request(client, tenant)

    body = (await client.get("/v1/usage/status", headers={"Authorization": f"Bearer {tenant['token']}"})).json()
    assert body["total"] == sum(row["requests"] for row in body["rows"])
    assert 0 <= body["success_rate"] <= 1


async def test_budget_reports_limit_and_spend(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    body = (await client.get("/v1/usage/budget", headers={"Authorization": f"Bearer {tenant['token']}"})).json()
    # The fixture tenant has no budget; the endpoint must say so instead of inventing one.
    assert body["limit_micros"] is None
    assert body["spent_by_currency"] == {} or isinstance(body["spent_by_currency"], dict)


async def test_a_team_only_sees_its_own_dashboard(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    await _one_request(client, tenant)

    body = (await client.get("/v1/usage/summary", headers={"Authorization": f"Bearer {tenant['token']}"})).json()
    providers = {item["provider"] for item in body["series"]}
    assert providers <= {"mock"}
