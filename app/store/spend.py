"""Every SQL statement against the spend ledger lives here, so the layer rule in
`tests/unit/test_layering.py` has exactly one place it must allow."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Float, cast, func, select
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
        "reserved_micros": row.reserved_micros,
        "bound_basis": row.bound_basis,
        "estimated_input_tokens": row.estimated_input_tokens,
        "output_bound_tokens": row.output_bound_tokens,
        "cost_micros": row.cost_micros,
        "currency": row.currency,
        "estimated": row.estimated,
        "incomplete": row.incomplete,
        "ttft_ms": row.ttft_ms,
        "latency_ms": row.latency_ms,
    }


async def usage_by_provider(session: AsyncSession, *, since: datetime, team_id: int) -> list[dict[str, Any]]:
    """Spend grouped by vendor and currency. A tenant scope is required."""
    statement = (
        select(
            SpendLog.provider,
            SpendLog.currency,
            func.count().label("requests"),
            func.coalesce(func.sum(SpendLog.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(SpendLog.cached_tokens), 0).label("cached_tokens"),
            func.coalesce(func.sum(SpendLog.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(SpendLog.cost_micros), 0).label("cost_micros"),
            func.coalesce(
                func.sum(
                    func.greatest(
                        SpendLog.cost_micros - func.coalesce(SpendLog.reserved_micros, SpendLog.cost_micros), 0
                    )
                ),
                0,
            ).label("overshoot_micros"),
        )
        .where(
            SpendLog.created_at >= since,
            SpendLog.team_id == team_id,
            SpendLog.provider.is_not(None),
        )
        .group_by(SpendLog.provider, SpendLog.currency)
        .order_by(func.sum(SpendLog.cost_micros).desc())
    )
    rows = (await session.execute(statement)).all()
    return [
        {
            "provider": row.provider,
            "currency": row.currency,
            "requests": int(row.requests),
            "input_tokens": int(row.input_tokens),
            "cached_tokens": int(row.cached_tokens),
            "output_tokens": int(row.output_tokens),
            "cost_micros": int(row.cost_micros),
            "overshoot_micros": int(row.overshoot_micros),
        }
        for row in rows
    ]


async def usage_series(session: AsyncSession, *, since: datetime, team_id: int) -> list[dict[str, Any]]:
    """Daily x vendor series for the dashboard. Buckets in UTC so the chart is deterministic."""
    day = func.date_trunc("day", SpendLog.created_at)
    statement = (
        select(
            day.label("day"),
            SpendLog.provider,
            SpendLog.currency,
            func.count().label("requests"),
            func.coalesce(func.sum(SpendLog.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(SpendLog.cached_tokens), 0).label("cached_tokens"),
            func.coalesce(func.sum(SpendLog.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(SpendLog.cost_micros), 0).label("cost_micros"),
        )
        .where(SpendLog.created_at >= since, SpendLog.team_id == team_id, SpendLog.provider.is_not(None))
        .group_by(day, SpendLog.provider, SpendLog.currency)
        .order_by(day)
    )
    rows = (await session.execute(statement)).all()
    return [
        {
            "day": row.day.date().isoformat(),
            "provider": row.provider,
            "currency": row.currency,
            "requests": int(row.requests),
            "input_tokens": int(row.input_tokens),
            "cached_tokens": int(row.cached_tokens),
            "output_tokens": int(row.output_tokens),
            "cost_micros": int(row.cost_micros),
        }
        for row in rows
    ]


async def latency_stats(session: AsyncSession, *, since: datetime, team_id: int) -> dict[str, Any]:
    """p50/p95 over the whole-team ledger. Percentiles are computed in SQL, not in Python."""
    statement = select(
        func.count().label("requests"),
        func.percentile_cont(0.5).within_group(SpendLog.latency_ms).label("p50"),
        func.percentile_cont(0.95).within_group(SpendLog.latency_ms).label("p95"),
        func.percentile_cont(0.5).within_group(SpendLog.ttft_ms).label("ttft_p50"),
        func.avg(cast(SpendLog.cached_tokens, Float) / func.nullif(SpendLog.input_tokens, 0)).label("cache_ratio"),
    ).where(
        SpendLog.created_at >= since,
        SpendLog.team_id == team_id,
        SpendLog.latency_ms.is_not(None),
    )
    row = (await session.execute(statement)).first()
    if row is None or not row.requests:
        return {"requests": 0, "p50_ms": None, "p95_ms": None, "ttft_p50_ms": None, "cache_ratio": None}
    return {
        "requests": int(row.requests),
        "p50_ms": float(row.p50) if row.p50 is not None else None,
        "p95_ms": float(row.p95) if row.p95 is not None else None,
        "ttft_p50_ms": float(row.ttft_p50) if row.ttft_p50 is not None else None,
        "cache_ratio": float(row.cache_ratio) if row.cache_ratio is not None else None,
    }


async def status_counts(session: AsyncSession, *, since: datetime, team_id: int) -> list[dict[str, Any]]:
    statement = (
        select(SpendLog.status, func.count().label("requests"))
        .where(SpendLog.created_at >= since, SpendLog.team_id == team_id)
        .group_by(SpendLog.status)
        .order_by(func.count().desc())
    )
    rows = (await session.execute(statement)).all()
    return [{"status": row.status, "requests": int(row.requests)} for row in rows]


async def spend_in_window(session: AsyncSession, *, since: datetime, team_id: int) -> dict[str, int]:
    """Spend per currency inside the window, for the budget gauge."""
    statement = (
        select(SpendLog.currency, func.coalesce(func.sum(SpendLog.cost_micros), 0).label("cost"))
        .where(SpendLog.created_at >= since, SpendLog.team_id == team_id)
        .group_by(SpendLog.currency)
    )
    rows = (await session.execute(statement)).all()
    return {row.currency: int(row.cost) for row in rows}
