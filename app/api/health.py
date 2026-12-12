from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.responses import Response

from app import redis_client
from app.config import get_settings
from app.quota import reconcile
from app.redis_client import get_redis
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

    # Reported, but never fails readiness: `strict` mode reads this itself and refuses admission,
    # while `admit` must keep serving through a reconciliation hiccup.
    reconciled, reconcile_reason = False, "unchecked"
    if redis_ok:
        try:
            reconciled, reconcile_reason = await reconcile.health(get_redis(settings), settings)
        except Exception:  # noqa: BLE001  # never let a health probe crash
            reconciled, reconcile_reason = False, "unavailable"

    healthy = database_ok and redis_ok
    payload = {
        "status": "ready" if healthy else "degraded",
        "database": database_ok,
        "redis": redis_ok,
        "budget_counters": {"reconciled": reconciled, "reason": reconcile_reason},
    }
    return JSONResponse(payload, status_code=200 if healthy else 503)


@router.get("/metrics")
async def metrics(_: Request) -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
