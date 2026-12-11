"""Every SQL statement against the spend ledger lives here, so the layer rule in
`tests/unit/test_layering.py` has exactly one place it must allow."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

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


async def find_spend_log(session: AsyncSession, request_id: str, *, team_id: int) -> dict[str, Any] | None:
    """One ledger row, scoped to the caller's team. Returns None when it is not theirs."""
    try:
        parsed = UUID(request_id)
    except ValueError:
        return None

    statement = select(SpendLog).where(SpendLog.request_id == parsed, SpendLog.team_id == team_id)
    row = (await session.execute(statement)).scalars().first()
    if row is None:
        return None
    return {
        "request_id": row.request_id,
        "alias": row.alias,
        "provider": row.provider,
        "upstream_model": row.upstream_model,
        "status": row.status,
        "http_status": row.http_status,
        "error_code": row.error_code,
        "stream": row.stream,
        "attempts": row.attempts,
        "input_tokens": row.input_tokens,
        "cached_tokens": row.cached_tokens,
        "output_tokens": row.output_tokens,
        "reasoning_tokens": row.reasoning_tokens,
        "cost_micros": row.cost_micros,
        "currency": row.currency,
        "estimated": row.estimated,
        "incomplete": row.incomplete,
        "ttft_ms": row.ttft_ms,
        "latency_ms": row.latency_ms,
    }
