from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Query, Request

from app.api.chat import authenticate
from app.config import get_settings
from app.store.db import get_sessionmaker
from app.store.spend import usage_by_provider

router = APIRouter()


@router.get("/v1/usage")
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
