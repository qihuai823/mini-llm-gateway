"""The exposition endpoint is only useful if it actually carries business numbers."""

from __future__ import annotations

import httpx
import pytest
from prometheus_client import REGISTRY

from app.main import app
from app.metrics import route_of

pytestmark = pytest.mark.asyncio


def sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=10) as http:
            yield http


async def test_request_counter_advances_for_a_known_route(client: httpx.AsyncClient) -> None:
    before = sample("gateway_requests_total", {"route": "health", "status": "200"})

    response = await client.get("/health")
    assert response.status_code == 200

    assert sample("gateway_requests_total", {"route": "health", "status": "200"}) == before + 1


async def test_duration_histogram_is_populated(client: httpx.AsyncClient) -> None:
    before = sample("gateway_request_duration_seconds_count", {"route": "health"})

    await client.get("/health")

    assert sample("gateway_request_duration_seconds_count", {"route": "health"}) == before + 1


async def test_exposition_exposes_the_business_metrics(client: httpx.AsyncClient) -> None:
    response = await client.get("/metrics")
    body = response.text

    assert response.status_code == 200
    for name in (
        "gateway_requests_total",
        "gateway_request_duration_seconds",
        "gateway_quota_rejections_total",
        "gateway_upstream_failures_total",
        "gateway_ledger_write_failures_total",
    ):
        assert name in body, f"{name} missing from /metrics"


def test_unknown_paths_collapse_to_one_label() -> None:
    """Per-path labels would blow up the series count on a public endpoint."""
    assert route_of("/v1/chat/completions") == "chat"
    assert route_of("/some/random/path") == "other"
