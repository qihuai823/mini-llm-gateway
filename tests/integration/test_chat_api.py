from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import select, text

import app.api.chat as chat_api
import app.services.ledger_writer as ledger_writer
from app.auth.virtual_key import generate_key
from app.config import get_settings
from app.main import app
from app.store import db
from app.store.db import get_sessionmaker
from app.store.models import (
    ApiKey,
    Deployment,
    ModelAccess,
    ModelAlias,
    Organization,
    PriceVersion,
    ProviderCredential,
    SpendLog,
    Team,
)
from app.store.spend import write_spend_log
from app.usage.ledger import LedgerEntry, LedgerWriteFailed

pytestmark = pytest.mark.asyncio

MOCK_PRICE = {
    "input_micros_per_1m": 2_000_000,
    "cached_micros_per_1m": 500_000,
    "output_micros_per_1m": 3_000_000,
}


@pytest.fixture
async def tenant() -> dict[str, object]:
    """Creates an isolated org with a mock deployment. Skips when Postgres is unavailable."""
    from datetime import UTC, datetime

    settings = get_settings()
    sessionmaker = get_sessionmaker(settings)
    token, digest, prefix = generate_key()
    suffix = uuid.uuid4().hex[:8]

    if not await db.ping(settings):
        pytest.skip("postgres unavailable")

    async with sessionmaker() as session:
        org = Organization(name=f"itest-org-{suffix}")
        session.add(org)
        await session.flush()
        team = Team(org_id=org.id, name=f"itest-team-{suffix}")
        session.add(team)
        await session.flush()
        session.add(ApiKey(team_id=team.id, name="itest-key", key_prefix=prefix, key_hash=digest))

        credential = ProviderCredential(
            org_id=org.id,
            provider="mock",
            name=f"itest-mock-{suffix}",
            base_url="mock://upstream",
            secret_cipher=b"",
            secret_hint="none",  # noqa: S106  # last-four hint, not a credential
        )
        session.add(credential)
        await session.flush()

        aliases = {}
        for alias, upstream in (
            ("itest-ok", "ok"),
            ("itest-broken", "server-error"),
            ("itest-denied", "ok"),
            ("itest-no-usage", "no-usage"),
        ):
            model_alias = ModelAlias(org_id=org.id, alias=f"{alias}-{suffix}")
            session.add(model_alias)
            await session.flush()
            session.add(
                Deployment(
                    alias_id=model_alias.id,
                    credential_id=credential.id,
                    upstream_model=upstream,
                    tier="test",
                    priority=1,
                    weight=1,
                )
            )
            aliases[alias] = model_alias.id
            if alias != "itest-denied":
                session.add(ModelAccess(team_id=team.id, alias_id=model_alias.id))

        fallback_alias = ModelAlias(org_id=org.id, alias=f"itest-fallback-{suffix}")
        session.add(fallback_alias)
        await session.flush()
        session.add_all(
            [
                Deployment(
                    alias_id=fallback_alias.id,
                    credential_id=credential.id,
                    upstream_model="server-error",
                    tier="test",
                    priority=1,
                    weight=1,
                ),
                Deployment(
                    alias_id=fallback_alias.id,
                    credential_id=credential.id,
                    upstream_model="ok",
                    tier="test",
                    priority=2,
                    weight=1,
                ),
            ]
        )
        session.add(ModelAccess(team_id=team.id, alias_id=fallback_alias.id))
        aliases["itest-fallback"] = fallback_alias.id

        price_row = PriceVersion(
            provider="mock",
            upstream_model="ok",
            version=1000 + int(suffix, 16) % 1000,
            currency="CNY",
            effective_from=datetime.now(UTC),
            **MOCK_PRICE,
        )
        session.add(price_row)
        await session.commit()
        price_version_id = price_row.id

    yield {
        "token": token,
        "suffix": suffix,
        "aliases": {name: f"{name}-{suffix}" for name in aliases},
        "org_id": org.id,
        "team_id": team.id,
    }

    async with sessionmaker() as session:
        for statement in (
            "delete from spend_logs where org_id = :org",
            "delete from model_access where team_id = :team",
            "delete from deployments where alias_id in (select id from model_aliases where org_id = :org)",
            "delete from model_aliases where org_id = :org",
            "delete from provider_credentials where org_id = :org",
            "delete from api_keys where team_id = :team",
            "delete from teams where id = :team",
            "delete from organizations where id = :org",
        ):
            await session.execute(text(statement), {"org": org.id, "team": team.id})  # noqa: S608  # fixed literals
        await session.execute(text("delete from price_versions where id = :pid"), {"pid": price_version_id})
        await session.commit()


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


def chat(model: str, *, stream: bool = False) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": stream}


async def test_success_writes_priced_ledger_row(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    model = tenant["aliases"]["itest-ok"]
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(model),
    )
    assert response.status_code == 200
    assert response.headers["x-mini-request-id"]

    await asyncio.sleep(0.4)
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        row = (
            await session.execute(select(SpendLog).where(SpendLog.org_id == tenant["org_id"], SpendLog.alias == model))
        ).scalar_one()

    assert row.status == "success"
    assert row.input_tokens == 10
    assert row.cached_tokens == 4
    assert row.output_tokens == 5
    assert row.cost_micros == 29
    assert row.incomplete is False
    assert row.estimated is False


async def test_unknown_model_returns_404_not_500(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat("definitely-not-a-model"),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_model_without_access_returns_403(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(tenant["aliases"]["itest-denied"]),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"


async def test_upstream_failure_is_mapped_and_recorded(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    model = tenant["aliases"]["itest-broken"]
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(model),
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"

    await asyncio.sleep(0.4)
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        row = (
            await session.execute(select(SpendLog).where(SpendLog.org_id == tenant["org_id"], SpendLog.alias == model))
        ).scalar_one()
    assert row.status == "failed"
    assert row.attempts == 1
    assert row.error_code == "upstream_error"


async def test_chunked_body_over_limit_is_rejected(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    async def oversized():
        for _ in range(3):
            yield b"x" * 500_000

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}", "content-type": "application/json"},
        content=oversized(),
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


async def test_models_endpoint_lists_only_granted_aliases(
    client: httpx.AsyncClient, tenant: dict[str, object]
) -> None:
    alias_names = tenant["aliases"]  # type: ignore[assignment]  # fixture always provides a mapping
    response = await client.get("/v1/models", headers={"Authorization": f"Bearer {tenant['token']}"})

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"

    ids = [item["id"] for item in body["data"]]
    assert alias_names["itest-ok"] in ids
    assert alias_names["itest-denied"] not in ids


async def test_unhandled_exception_is_openai_shaped(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected failure")

    monkeypatch.setattr(chat_api, "resolve_target", explode)
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(tenant["aliases"]["itest-ok"]),
    )
    assert response.status_code == 500
    body = response.json()["error"]
    assert body["code"] == "internal_error"
    assert body["type"] == "api_error"
    assert len(body["request_id"]) == 32


async def test_missing_usage_falls_back_to_estimate(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    model = tenant["aliases"]["itest-no-usage"]
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(model),
    )
    assert response.status_code == 200

    await asyncio.sleep(0.4)
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        row = (
            await session.execute(select(SpendLog).where(SpendLog.org_id == tenant["org_id"], SpendLog.alias == model))
        ).scalar_one()
    assert row.estimated is True
    assert row.output_tokens > 0


async def test_streaming_returns_sse_ordering(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    model = tenant["aliases"]["itest-ok"]
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(model, stream=True),
    ) as response:
        body = b"".join([chunk async for chunk in response.aiter_bytes()])

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert b"[DONE]" in body
    assert body.count(b"data:") >= 2


async def test_failing_primary_falls_back_to_the_next_deployment(
    client: httpx.AsyncClient, tenant: dict[str, object]
) -> None:
    model = tenant["aliases"]["itest-fallback"]
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(model),
    )

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "mock reply"

    await asyncio.sleep(0.4)
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        row = (
            await session.execute(select(SpendLog).where(SpendLog.org_id == tenant["org_id"], SpendLog.alias == model))
        ).scalar_one()
    assert row.status == "success"
    assert row.upstream_model == "ok"
    assert row.attempts == 2


async def test_ledger_row_exists_before_the_response_returns(
    client: httpx.AsyncClient, tenant: dict[str, object]
) -> None:
    """The bill must be durable before the caller is told the request succeeded."""
    model = tenant["aliases"]["itest-ok"]
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(model),
    )
    assert response.status_code == 200

    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        row = (
            await session.execute(select(SpendLog).where(SpendLog.org_id == tenant["org_id"], SpendLog.alias == model))
        ).scalar_one_or_none()
    assert row is not None, "ledger row must already be committed when the client got its 200"


async def test_ledger_write_failure_returns_500(
    client: httpx.AsyncClient, tenant: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serving traffic without a bill is worse than failing the request."""

    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise LedgerWriteFailed("simulated database outage")

    monkeypatch.setattr(ledger_writer, "write_spend_log", refuse)
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant['token']}"},
        json=chat(tenant["aliases"]["itest-ok"]),
    )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"

    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        count = (
            await session.execute(
                text("select count(*) from spend_logs where org_id = :org"), {"org": tenant["org_id"]}
            )
        ).scalar_one()
    assert count == 0


async def test_same_request_id_never_produces_two_bills(tenant: dict[str, object]) -> None:
    """Internal retries reuse the request id; the second write must be a no-op, not a duplicate bill."""
    request_id = uuid.uuid4()
    entry = LedgerEntry(
        request_id=request_id,
        org_id=tenant["org_id"],
        team_id=tenant["team_id"],
        api_key_id=1,
        key_name="retry-key",
        alias="itest-ok",
        deployment_id=None,
        provider="mock",
        upstream_model="ok",
        stream=False,
        attempts=1,
        status="success",
        http_status=200,
        error_code=None,
        input_tokens=10,
        output_tokens=5,
        cost_micros=29,
    )

    sessionmaker = get_sessionmaker(get_settings())
    await write_spend_log(sessionmaker, entry.to_row())
    await write_spend_log(sessionmaker, entry.to_row())

    async with sessionmaker() as session:
        rows = (
            await session.execute(
                text("select count(*), coalesce(sum(cost_micros), 0) from spend_logs where request_id = :rid"),
                {"rid": request_id},
            )
        ).one()
    assert rows[0] == 1
    assert rows[1] == 29
