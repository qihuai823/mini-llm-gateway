from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.chat import authenticate
from app.config import get_settings
from app.store import repos
from app.store.db import get_sessionmaker

router = APIRouter()


@router.get("/v1/models")
async def list_models(request: Request) -> dict[str, object]:
    """The aliases this key may call, in the shape OpenAI clients expect."""
    settings = get_settings()

    async with get_sessionmaker(settings)() as session:
        principal = await authenticate(request, settings, session)
        aliases = await repos.list_visible_aliases(session, team_id=principal.team_id, org_id=principal.org_id)

    return {
        "object": "list",
        "data": [
            {"id": alias, "object": "model", "created": 0, "owned_by": "mini-llm-gateway"}
            for alias in aliases
        ],
    }
