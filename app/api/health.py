from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.responses import Response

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
    payload = {"status": "ready" if database_ok else "degraded", "database": database_ok}
    return JSONResponse(payload, status_code=200 if database_ok else 503)


@router.get("/metrics")
async def metrics(_: Request) -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
