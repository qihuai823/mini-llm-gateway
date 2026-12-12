from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.virtual_key import KeyRecord
from app.store.models import (
    ApiKey,
    Budget,
    Deployment,
    ModelAccess,
    ModelAlias,
    PriceVersion,
    ProviderCredential,
    Team,
)
from app.usage.pricing import Price


@dataclass(frozen=True, slots=True)
class DeploymentRow:
    deployment_id: int
    priority: int
    weight: int
    tier: str
    provider: str
    upstream_model: str
    base_url: str
    secret_cipher: bytes
    timeouts: dict[str, object]
    max_concurrency: int


ModelAliasRow = ModelAlias


class AliasNotFound(Exception):
    pass


class AliasNotAllowed(Exception):
    pass


class NoDeployment(Exception):
    pass


async def fetch_key_record(session: AsyncSession, key_hash: bytes) -> KeyRecord | None:
    stmt = (
        select(ApiKey.id, ApiKey.name, ApiKey.status, ApiKey.expires_at, Team.org_id, Team.id)
        .join(Team, Team.id == ApiKey.team_id)
        .where(ApiKey.key_hash == key_hash)
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    return KeyRecord(
        api_key_id=row[0],
        key_name=row[1],
        status=row[2],
        expires_at=row[3],
        org_id=row[4],
        team_id=row[5],
    )


async def resolve_org_alias(session: AsyncSession, org_id: int, alias: str) -> ModelAlias:
    stmt = select(ModelAlias).where(ModelAlias.org_id == org_id, ModelAlias.alias == alias)
    found = (await session.execute(stmt)).scalar_one_or_none()
    if found is None:
        raise AliasNotFound(alias)
    return found


async def team_can_access(session: AsyncSession, team_id: int, alias_id: int) -> bool:
    stmt = select(ModelAccess.id).where(ModelAccess.team_id == team_id, ModelAccess.alias_id == alias_id)
    return (await session.execute(stmt)).first() is not None


async def load_deployments(session: AsyncSession, alias_id: int, org_id: int) -> list[DeploymentRow]:
    stmt = (
        select(
            Deployment.id,
            Deployment.priority,
            Deployment.weight,
            Deployment.tier,
            ProviderCredential.provider,
            Deployment.upstream_model,
            ProviderCredential.base_url,
            ProviderCredential.secret_cipher,
            Deployment.timeouts,
            Deployment.max_concurrency,
        )
        .join(ProviderCredential, ProviderCredential.id == Deployment.credential_id)
        .where(
            Deployment.alias_id == alias_id,
            Deployment.status == "active",
            ProviderCredential.status == "active",
            ProviderCredential.org_id == org_id,
        )
        .order_by(Deployment.priority, Deployment.id)
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        raise NoDeployment(f"alias_id={alias_id}")
    return [
        DeploymentRow(
            deployment_id=row[0],
            priority=row[1],
            weight=row[2],
            tier=row[3],
            provider=row[4],
            upstream_model=row[5],
            base_url=row[6],
            secret_cipher=row[7],
            timeouts=row[8] or {},
            max_concurrency=row[9],
        )
        for row in rows
    ]


async def resolve_price(session: AsyncSession, provider: str, upstream_model: str) -> Price | None:
    stmt = (
        select(PriceVersion)
        .where(
            PriceVersion.provider == provider,
            PriceVersion.upstream_model == upstream_model,
            PriceVersion.is_active.is_(True),
            PriceVersion.effective_from <= datetime.now(UTC),
        )
        .order_by(PriceVersion.version.desc())
        .limit(1)
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None
    return Price(
        version_id=row.id,
        currency=row.currency,
        input_micros_per_1m=row.input_micros_per_1m,
        cached_micros_per_1m=row.cached_micros_per_1m,
        output_micros_per_1m=row.output_micros_per_1m,
        reasoning_micros_per_1m=row.reasoning_micros_per_1m,
        peak_multiplier_bp=row.peak_multiplier_bp,
        peak_windows=tuple((int(start), int(end)) for start, end in (row.peak_windows or [])),
        peak_weekdays_only=row.peak_weekdays_only,
        max_output_tokens=row.max_output_tokens,
        max_reasoning_tokens=row.max_reasoning_tokens,
    )


async def load_budget_rows(session: AsyncSession, *, org_id: int, team_id: int, api_key_id: int) -> list[Budget]:
    """Every applicable window for this caller. Choosing the most specific one is policy, not SQL."""
    statement = select(Budget).where(
        Budget.scope_type.in_(["key", "team", "org"]),
        Budget.scope_id.in_([api_key_id, team_id, org_id]),
    )
    return list((await session.execute(statement)).scalars().all())


async def all_budgets(session: AsyncSession) -> list[Any]:
    """Every configured budget, for periodic reconciliation against the ledger."""
    statement = select(Budget).where(Budget.scope_type.in_(["key", "team", "org"]))
    return list((await session.execute(statement)).scalars().all())


async def list_deployments_summary(session: AsyncSession) -> list[tuple[int, str, int, str, str]]:
    """Read-only view for the admin health endpoint."""
    statement = select(
        Deployment.id,
        Deployment.tier,
        Deployment.priority,
        Deployment.upstream_model,
        Deployment.status,
    ).order_by(Deployment.id)
    return [(row[0], row[1], row[2], row[3], row[4]) for row in (await session.execute(statement)).all()]


async def list_visible_aliases(session: AsyncSession, *, team_id: int, org_id: int) -> list[str]:
    """Aliases this team may call: granted to the team and owned by its organisation."""
    statement = (
        select(ModelAlias.alias)
        .join(ModelAccess, ModelAccess.alias_id == ModelAlias.id)
        .where(ModelAccess.team_id == team_id, ModelAlias.org_id == org_id)
        .order_by(ModelAlias.alias)
    )
    return [row[0] for row in (await session.execute(statement)).all()]


async def provider_labels(session: AsyncSession) -> list[tuple[str, str]]:
    """Distinct (provider, base_url) pairs, for the startup audit."""
    statement = select(ProviderCredential.provider, ProviderCredential.base_url).distinct()
    rows = (await session.execute(statement)).all()
    return [(row[0], row[1]) for row in rows]
