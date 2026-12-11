from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Query, Request

from app.api.chat import authenticate
from app.config import get_settings
from app.store.db import get_sessionmaker
from app.store.spend import latency_stats, spend_in_window, status_counts, usage_by_provider, usage_series

router = APIRouter(prefix="/v1/usage")

DAYS = Query(default=7, ge=1, le=90)


@router.get("")
async def usage(
    request: Request,
    since_hours: int = Query(default=24, ge=1, le=24 * 90),
) -> dict[str, object]:
    """Spend per vendor for the caller's team.

    Costs are grouped by (provider, currency): DeepSeek bills in USD and Qwen in CNY, so a single
    mixed total would be meaningless. This is the data a client cannot get from a vendor console,
    because it spans every vendor the team used through this gateway.
    """
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(hours=since_hours)

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        rows = await usage_by_provider(session, since=since, team_id=principal.team_id)

    return {
        "since": since.isoformat(),
        "window_hours": since_hours,
        "rows": rows,
        "requests": sum(int(row["requests"]) for row in rows),
        "overshoot_micros": sum(int(row.get("overshoot_micros") or 0) for row in rows),
    }


@router.get("/summary")
async def summary(request: Request, days: int = DAYS) -> dict[str, object]:
    """Daily x vendor series plus totals, for the dashboard charts."""
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(days=days)

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        series = await usage_series(session, since=since, team_id=principal.team_id)
        per_vendor = await usage_by_provider(session, since=since, team_id=principal.team_id)

    return {
        "days": days,
        "since": since.isoformat(),
        "series": series,
        "by_provider": per_vendor,
        "requests": sum(int(item["requests"]) for item in series),
        "cost_by_currency": _cost_by_currency(series),
    }


@router.get("/latency")
async def latency(request: Request, days: int = DAYS) -> dict[str, object]:
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(days=days)

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        stats = await latency_stats(session, since=since, team_id=principal.team_id)

    return {"days": days, **stats}


@router.get("/status")
async def status(request: Request, days: int = DAYS) -> dict[str, object]:
    settings = get_settings()
    since = datetime.now(UTC) - timedelta(days=days)

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        rows = await status_counts(session, since=since, team_id=principal.team_id)

    total = sum(row["requests"] for row in rows)
    success = sum(row["requests"] for row in rows if row["status"] == "success")
    return {
        "days": days,
        "total": total,
        "success_rate": (success / total) if total else None,
        "rows": rows,
    }


@router.get("/budget")
async def budget(request: Request) -> dict[str, object]:
    """The team's limit next to what has been spent, so the gauge can show a real fraction."""
    from app.quota.budget import load_budget

    settings = get_settings()
    window_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        budget_row = await load_budget(
            session, org_id=principal.org_id, team_id=principal.team_id, api_key_id=principal.api_key_id
        )
        spent = await spend_in_window(session, since=window_start, team_id=principal.team_id)

    limit = budget_row.limit_micros if budget_row else None
    return {
        "scope": budget_row.scope_type if budget_row else None,
        "limit_micros": limit,
        "spent_by_currency": spent,
        "window_start": window_start.isoformat(),
    }


def _cost_by_currency(series: list[dict[str, object]]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for item in series:
        currency = str(item["currency"])
        cost = item["cost_micros"]
        totals[currency] = totals.get(currency, 0) + (cost if isinstance(cost, int) else int(str(cost)))
    return totals
