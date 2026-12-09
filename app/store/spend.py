"""Every SQL statement against the spend ledger lives here, so the layer rule in
`tests/unit/test_layering.py` has exactly one place it must allow."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.store.models import SpendLog


async def write_spend_log(sessionmaker: async_sessionmaker[AsyncSession], row: dict[str, Any]) -> None:
    """Inserts one ledger row and commits it. A duplicate request id is a silent no-op."""
    async with sessionmaker() as session:
        statement = pg_insert(SpendLog).values(**row).on_conflict_do_nothing(index_elements=["request_id"])
        await session.execute(statement)
        await session.commit()


async def write_spend_logs(sessionmaker: async_sessionmaker[AsyncSession], rows: list[dict[str, Any]]) -> None:
    """Bulk variant for maintenance scripts, not used on the request path."""
    if not rows:
        return
    async with sessionmaker() as session:
        await session.execute(pg_insert(SpendLog), rows)
        await session.commit()


async def sum_cost_since(
    session: AsyncSession,
    *,
    since: datetime,
    org_id: int | None = None,
    team_id: int | None = None,
    api_key_id: int | None = None,
) -> int:
    """Total spend inside a window. Callers must pass exactly one tenant scope."""
    statement = select(func.coalesce(func.sum(SpendLog.cost_micros), 0)).where(SpendLog.created_at >= since)
    if api_key_id is not None:
        statement = statement.where(SpendLog.api_key_id == api_key_id)
    elif team_id is not None:
        statement = statement.where(SpendLog.team_id == team_id)
    elif org_id is not None:
        statement = statement.where(SpendLog.org_id == org_id)
    else:
        raise ValueError("a tenant scope is required")
    return int((await session.execute(statement)).scalar_one())
