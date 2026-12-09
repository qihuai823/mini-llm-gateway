"""Tenant isolation, proven path by path.

The design uses no database row-level security, so the guarantee rests on two things: every query
takes an explicit scope, and this file tries to break that from the outside.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text

from app.auth.virtual_key import generate_key
from app.config import get_settings
from app.main import app
from app.store import repos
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

pytestmark = pytest.mark.asyncio

CHAT = {"model": "shared", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}


@pytest.fixture
async def two_orgs() -> dict[str, object]:
    """Two organizations that both name an alias "shared", plus aliases only one of them owns."""
    settings = get_settings()
    sessionmaker = get_sessionmaker(settings)
    suffix = uuid.uuid4().hex[:8]
    issued: dict[str, str] = {}

    try:
        async with sessionmaker() as session:
            for label in ("alpha", "beta"):
                org = Organization(name=f"iso-{label}-{suffix}")
                session.add(org)
                await session.flush()
                team = Team(org_id=org.id, name=f"team-{label}-{suffix}")
                session.add(team)
                await session.flush()

                token, digest, prefix = generate_key()
                session.add(ApiKey(team_id=team.id, name=f"key-{label}", key_prefix=prefix, key_hash=digest))
                issued[label] = token

                credential = ProviderCredential(
                    org_id=org.id,
                    provider="mock",
                    name=f"mock-{label}-{suffix}",
                    base_url="mock://upstream",
                    secret_cipher=b"",
                    secret_hint="none",  # noqa: S106  # last-four hint, not a credential
                )
                session.add(credential)
                await session.flush()

                for alias_name, granted in (("shared", True), ("only-alpha", label == "alpha")):
                    alias = ModelAlias(org_id=org.id, alias=f"{alias_name}" if alias_name == "shared" else alias_name)
                    if alias_name == "only-alpha" and label == "beta":
                        continue
                    session.add(alias)
                    await session.flush()
                    session.add(
                        Deployment(
                            alias_id=alias.id,
                            credential_id=credential.id,
                            upstream_model="ok",
                            tier="test",
                            priority=1,
                            weight=1,
                        )
                    )
                    if granted:
                        session.add(ModelAccess(team_id=team.id, alias_id=alias.id))

                # one alias the team can see but not use
                if label == "alpha":
                    blocked = ModelAlias(org_id=org.id, alias="no-access")
                    session.add(blocked)
                    await session.flush()
                    session.add(
                        Deployment(
                            alias_id=blocked.id,
                            credential_id=credential.id,
                            upstream_model="ok",
                            tier="test",
                            priority=1,
                            weight=1,
                        )
                    )

            session.add(
                PriceVersion(
                    provider="mock",
                    upstream_model="ok",
                    version=2000 + int(suffix, 16) % 500,
                    currency="CNY",
                    input_micros_per_1m=2_000_000,
                    cached_micros_per_1m=500_000,
                    output_micros_per_1m=3_000_000,
                    effective_from=datetime.now(UTC),
                )
            )
            await session.commit()

            org_ids = {
                row[0]: row[1]
                for row in (
                    await session.execute(
                        text("select name, id from organizations where name like :pattern"),
                        {"pattern": f"iso-%-{suffix}"},
                    )
                ).all()
            }
    except Exception as exc:  # noqa: BLE001  # any connection failure means the suite cannot run here
        pytest.skip(f"postgres unavailable: {str(exc)[:120]}")

    yield {
        "tokens": issued,
        "suffix": suffix,
        "alpha_org": org_ids[f"iso-alpha-{suffix}"],
        "beta_org": org_ids[f"iso-beta-{suffix}"],
    }

    async with sessionmaker() as session:
        orgs = (org_ids[f"iso-alpha-{suffix}"], org_ids[f"iso-beta-{suffix}"])
        # Deletes run in dependency order across both orgs: one test deliberately makes beta's
        # deployment point at alpha's credential, so per-org loops would hit the foreign key.
        for statement in (
            "delete from spend_logs where org_id = any(:orgs)",
            "delete from model_access where team_id in (select id from teams where org_id = any(:orgs))",
            "delete from deployments where alias_id in (select id from model_aliases where org_id = any(:orgs))",
            "delete from model_aliases where org_id = any(:orgs)",
            "delete from provider_credentials where org_id = any(:orgs)",
            "delete from api_keys where team_id in (select id from teams where org_id = any(:orgs))",
            "delete from teams where org_id = any(:orgs)",
            "delete from organizations where id = any(:orgs)",
        ):
            await session.execute(text(statement), {"orgs": list(orgs)})  # noqa: S608  # fixed statement text
        await session.commit()


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_1_alias_of_another_org_is_invisible(client: httpx.AsyncClient, two_orgs: dict[str, object]) -> None:
    response = await client.post(
        "/v1/chat/completions",
        headers=auth(two_orgs["tokens"]["beta"]),
        json={**CHAT, "model": "only-alpha"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_2_same_alias_name_resolves_to_the_callers_own_org(
    client: httpx.AsyncClient, two_orgs: dict[str, object]
) -> None:
    for label, org_key in (("alpha", "alpha_org"), ("beta", "beta_org")):
        response = await client.post("/v1/chat/completions", headers=auth(two_orgs["tokens"][label]), json=CHAT)
        assert response.status_code == 200

        await asyncio.sleep(0.05)
        sessionmaker = get_sessionmaker(get_settings())
        async with sessionmaker() as session:
            row = (
                await session.execute(
                    select(SpendLog)
                    .where(SpendLog.org_id == two_orgs[org_key], SpendLog.request_id.is_not(None))
                    .order_by(SpendLog.id.desc())
                    .limit(1)
                )
            ).scalar_one()
        assert row.org_id == two_orgs[org_key]
        assert row.alias == "shared"


async def test_3_alias_without_team_grant_is_refused(client: httpx.AsyncClient, two_orgs: dict[str, object]) -> None:
    response = await client.post(
        "/v1/chat/completions",
        headers=auth(two_orgs["tokens"]["alpha"]),
        json={**CHAT, "model": "no-access"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"


async def test_4_deployment_cannot_borrow_another_orgs_credential(two_orgs: dict[str, object]) -> None:
    """A deployment is only usable when its credential belongs to the same org as the alias."""
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        alpha_credential = (
            await session.execute(
                select(ProviderCredential.id).where(ProviderCredential.org_id == two_orgs["alpha_org"])
            )
        ).scalar_one()
        beta_alias = (
            await session.execute(
                select(ModelAlias.id).where(ModelAlias.org_id == two_orgs["beta_org"], ModelAlias.alias == "only-alpha")
            )
        ).scalar_one_or_none()

        # Beta tries to reach alpha's credential through an alias it owns.
        smuggled = ModelAlias(org_id=two_orgs["beta_org"], alias=f"smuggled-{two_orgs['suffix']}")
        session.add(smuggled)
        await session.flush()
        session.add(
            Deployment(
                alias_id=smuggled.id,
                credential_id=alpha_credential,
                upstream_model="ok",
                tier="test",
                priority=1,
                weight=1,
            )
        )
        await session.commit()

        with pytest.raises(repos.NoDeployment):
            await repos.load_deployments(session, smuggled.id, int(two_orgs["beta_org"]))  # type: ignore[arg-type]

        assert beta_alias is None


async def test_5_revoked_key_is_rejected(client: httpx.AsyncClient, two_orgs: dict[str, object]) -> None:
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        await session.execute(
            text("update api_keys set status = 'revoked' where team_id in (select id from teams where org_id = :org)"),
            {"org": two_orgs["beta_org"]},
        )
        await session.commit()

    response = await client.post("/v1/chat/completions", headers=auth(two_orgs["tokens"]["beta"]), json=CHAT)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "key_revoked"


async def test_6_expired_key_is_rejected(client: httpx.AsyncClient, two_orgs: dict[str, object]) -> None:
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        await session.execute(
            text("update api_keys set expires_at = :when where team_id in (select id from teams where org_id = :org)"),
            {"when": datetime.now(UTC) - timedelta(seconds=5), "org": two_orgs["alpha_org"]},
        )
        await session.commit()

    response = await client.post("/v1/chat/completions", headers=auth(two_orgs["tokens"]["alpha"]), json=CHAT)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "key_expired"
