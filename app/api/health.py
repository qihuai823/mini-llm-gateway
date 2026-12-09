from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.responses import Response

from app import redis_client
from app.config import get_settings
from app.store import db

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
async def ready() -> Response:
    settings = get_settings()
    database_ok = await db.ping(settings)
    redis_ok = await redis_client.ping(settings)
    healthy = database_ok and redis_ok
    payload = {
        "status": "ready" if healthy else "degraded",
        "database": database_ok,
        "redis": redis_ok,
    }
    return JSONResponse(payload, status_code=200 if healthy else 503)


@router.get("/metrics")
async def metrics(_: Request) -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
