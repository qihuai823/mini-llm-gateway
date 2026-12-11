from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.chat import authenticate
from app.config import get_settings
from app.errors import ErrorCode, GatewayError
from app.store.db import get_sessionmaker
from app.store.spend import find_spend_log

router = APIRouter()


@router.get("/v1/requests/{request_id}")
async def request_detail(request: Request, request_id: str) -> dict[str, object]:
    """What the gateway recorded for one request.

    Scoped by the caller's own virtual key: a team can only see its own rows, so the workbench can
    show per-request cost without handing a master key to the browser.
    """
    settings = get_settings()

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        row = await find_spend_log(session, request_id, team_id=principal.team_id)

    if row is None:
        raise GatewayError(ErrorCode.model_not_found, "request not found for this team")

    result: dict[str, object] = {key: value for key, value in row.items()}
    result["request_id"] = str(row["request_id"])
    return result
