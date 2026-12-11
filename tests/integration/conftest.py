from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app import redis_client as redis_module
from app.api.chat import reset_key_cache
from app.auth.virtual_key import generate_key
from app.config import get_settings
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
    Team,
)

MOCK_PRICE = {
    "input_micros_per_1m": 2_000_000,
    "cached_micros_per_1m": 500_000,
    "output_micros_per_1m": 3_000_000,
    "reasoning_micros_per_1m": 3_000_000,
}


@pytest.fixture(autouse=True)
async def fresh_clients():
    """pytest gives every test its own event loop, so pooled clients must not outlive one."""
    yield
    reset_key_cache()
    await db.dispose()
    await redis_module.close()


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
