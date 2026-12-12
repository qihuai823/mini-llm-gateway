"""Budget enforcement modes: off records, admit estimates, strict demands a proof."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text

from app.config import Settings, get_settings
from app.main import app
from app.quota import reconcile
from app.store.db import get_sessionmaker

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


async def _grant_budget(tenant: dict[str, object], limit: int = 10_000_000) -> None:
    async with get_sessionmaker(get_settings())() as session:
        await session.execute(
            text(
                "insert into budgets (scope_type, scope_id, period, limit_micros, action)"
                " values ('team', :team, 'monthly', :limit, 'block')"
            ),
            {"team": tenant["team_id"], "limit": limit},
        )
        await session.commit()


async def _declare_caps(upstream_model: str, *, output: int | None, reasoning: int | None) -> None:
    """Declare caps on the row the request will actually resolve (highest active version)."""
    async with get_sessionmaker(get_settings())() as session:
        row_id = await session.scalar(
            text(
                "select id from price_versions where provider = 'mock' and upstream_model = :model"
                " and is_active order by version desc limit 1"
            ),
            {"model": upstream_model},
        )
        assert row_id is not None, "no active price row to attach caps to"
        await session.execute(
            text(
                "update price_versions set max_output_tokens = :output, max_reasoning_tokens = :reasoning"
                " where id = :row_id"
            ),
            {"output": output, "reasoning": reasoning, "row_id": row_id},
        )
        await session.commit()


async def _clear_caps(upstream_model: str) -> None:
    await _declare_caps(upstream_model, output=None, reasoning=None)


def _settings_with(mode: str) -> Settings:
    base = get_settings()
    return base.model_copy(update={"budget_enforcement": mode})


class _PatchedSettings:
    """Patch the settings the chat endpoint reads; everything else keeps its normal config."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
        from app.api import chat

        self._chat = chat
        self._monkeypatch = monkeypatch
        self._value = _settings_with(mode)

    def __enter__(self) -> Settings:
        self._monkeypatch.setattr(self._chat, "get_settings", lambda: self._value)
        return self._value

    def __exit__(self, *exc: object) -> None:
        self._monkeypatch.undo()


async def _chat(client: httpx.AsyncClient, tenant: dict[str, object], alias: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )


async def test_off_mode_never_blocks(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A budget of 1 micro is exhausted after the first request; `off` must still serve traffic.
    await _grant_budget(tenant, limit=1)
    alias = tenant["aliases"]["itest-ok"]

    with _PatchedSettings(monkeypatch, "off"):
        first = await _chat(client, tenant, alias)
        second = await _chat(client, tenant, alias)

    assert first.status_code == 200
    assert second.status_code == 200


async def test_admit_mode_blocks_when_the_reservation_exceeds_the_limit(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _grant_budget(tenant, limit=1)
    alias = tenant["aliases"]["itest-ok"]

    with _PatchedSettings(monkeypatch, "admit"):
        response = await _chat(client, tenant, alias)

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "budget_exceeded"


async def test_strict_rejects_when_the_model_declares_no_caps(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _grant_budget(tenant)
    alias = tenant["aliases"]["itest-ok"]
    await _clear_caps("ok")

    with _PatchedSettings(monkeypatch, "strict"):
        response = await _chat(client, tenant, alias)

    assert response.status_code == 402
    assert response.json()["error"]["code"] == "budget_unevaluable"


async def test_strict_admits_and_records_the_provenance(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _grant_budget(tenant)
    alias = tenant["aliases"]["itest-ok"]
    await _declare_caps("ok", output=1024, reasoning=0)

    try:
        with _PatchedSettings(monkeypatch, "strict"):
            response = await _chat(client, tenant, alias)
        assert response.status_code == 200, response.text

        request_id = response.headers["x-mini-request-id"]
        detail = await client.get(f"/v1/requests/{request_id}", headers={"Authorization": f"Bearer {tenant['token']}"})
        body = detail.json()
        assert body["bound_basis"] == "bytes"
        assert body["estimated_input_tokens"] > 0
        # Bounded by the request's own max_tokens (8), not by the model ceiling (1024).
        assert body["output_bound_tokens"] == 8
        assert body["reserved_micros"] > 0
    finally:
        await _clear_caps("ok")


async def test_strict_fails_closed_when_counters_are_not_trustworthy(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _grant_budget(tenant)
    alias = tenant["aliases"]["itest-ok"]
    await _declare_caps("ok", output=1024, reasoning=0)

    async def unhealthy(redis, settings, *, now_s=None):  # noqa: ANN001, ANN202
        return False, "reconciliation_stale"

    try:
        monkeypatch.setattr(reconcile, "health", unhealthy)
        with _PatchedSettings(monkeypatch, "strict"):
            response = await _chat(client, tenant, alias)
        assert response.status_code == 402
        assert "reconciliation_stale" in response.json()["error"]["message"]
    finally:
        await _clear_caps("ok")


async def test_reconcile_health_reports_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.asyncio import Redis

    class FakeRedis:
        def __init__(self, at: int | None, state: bytes | None = b"ok") -> None:
            self._at, self._state = at, state

        async def get(self, key: str) -> bytes | None:
            return self._at if key.endswith("reconciled_at") else self._state

    settings = get_settings()
    healthy, reason = await reconcile.health(FakeRedis(None), settings)  # type: ignore[arg-type]
    assert (healthy, reason) == (False, "never_reconciled")

    stale_at = int(__import__("time").time()) - settings.budget_rebuild_interval_s * 3
    healthy, reason = await reconcile.health(FakeRedis(stale_at), settings)  # type: ignore[arg-type]
    assert (healthy, reason) == (False, "reconciliation_stale")

    fresh_at = int(__import__("time").time())
    healthy, reason = await reconcile.health(FakeRedis(fresh_at), settings)  # type: ignore[arg-type]
    assert (healthy, reason) == (True, "ok")

    healthy, reason = await reconcile.health(FakeRedis(fresh_at, b"failed: boom"), settings)  # type: ignore[arg-type]
    assert (healthy, reason) == (False, "reconcile_failed")
    del Redis
