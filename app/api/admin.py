from __future__ import annotations

import secrets

from fastapi import APIRouter, Request
from sqlalchemy import select

from app.auth.virtual_key import parse_bearer
from app.config import get_settings
from app.errors import ErrorCode, GatewayError
from app.redis_client import get_redis
from app.routing import breaker
from app.store.db import get_sessionmaker
from app.store.models import Deployment

router = APIRouter(prefix="/admin")


def require_master(request: Request) -> None:
    settings = get_settings()
    token = parse_bearer(request.headers.get("authorization"))
    if not secrets.compare_digest(token, settings.master_key):
        raise GatewayError(ErrorCode.invalid_api_key, "master key required")


@router.get("/deployments/health")
async def deployments_health(request: Request) -> dict[str, object]:
    require_master(request)
    settings = get_settings()

    async with get_sessionmaker(settings)() as session:
        rows = (
            await session.execute(
                select(
                    Deployment.id,
                    Deployment.tier,
                    Deployment.priority,
                    Deployment.upstream_model,
                    Deployment.status,
                ).order_by(Deployment.id)
            )
        ).all()

    states = await breaker.snapshot(get_redis(settings), [row[0] for row in rows])
    return {
        "deployments": [
            {
                "deployment_id": row[0],
                "tier": row[1],
                "priority": row[2],
                "upstream_model": row[3],
                "status": row[4],
                "breaker": states.get(row[0], {"state": breaker.CLOSED, "failures": 0}),
            }
            for row in rows
        ]
    }
