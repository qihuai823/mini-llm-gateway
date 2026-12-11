from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from redis.asyncio import Redis

from app import metrics
from app.config import Settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event
from app.quota import concurrency
from app.quota.budget import utc_now
from app.redis_client import get_redis
from app.routing import breaker
from app.store.repos import DeploymentRow

FALLBACK_CODES = frozenset(
    {
        ErrorCode.upstream_error,
        ErrorCode.upstream_timeout,
        ErrorCode.upstream_rate_limited,
        ErrorCode.no_healthy_deployment,
    }
)


async def run_with_fallback[T](
    settings: Settings,
    sequence: Sequence[DeploymentRow],
    operation: Callable[[DeploymentRow], Awaitable[T]],
) -> tuple[T, DeploymentRow, int]:
    """Tries deployments in order, skipping ones whose breaker is open or whose slots are full."""
    redis = get_redis(settings)
    now = utc_now()
    last_error: GatewayError | None = None
    attempts = 0

    for row in sequence:
        attempts += 1
        if not await _allow(redis, row.deployment_id, now):
            continue

        if not await _acquire(redis, row.deployment_id, row.max_concurrency, settings.reserve_ttl_s * 1000):
            log_event("deployment_saturated", deployment_id=row.deployment_id)
            continue

        try:
            result = await operation(row)
        except GatewayError as exc:
            exc.deployment = row
            if exc.code not in FALLBACK_CODES:
                raise
            metrics.upstream_failures.labels(provider=row.provider).inc()
            cooldown = await _failure(redis, settings, row.deployment_id, now)
            log_event(
                "deployment_failed",
                deployment_id=row.deployment_id,
                provider=row.provider,
                code=exc.code.value,
                cooldown_ms=cooldown,
            )
            last_error = exc
            continue
        else:
            await _success(redis, row.deployment_id)
            return result, row, attempts
        finally:
            await _release(redis, row.deployment_id)

    if last_error is not None:
        raise last_error
    raise GatewayError(ErrorCode.no_healthy_deployment, "every deployment is cooling down or saturated")


async def _allow(redis: Redis, deployment_id: int, now: datetime) -> bool:
    try:
        return await breaker.allow(redis, deployment_id, now)
    except Exception as exc:  # noqa: BLE001  # a broken breaker must not block traffic
        log_event("breaker_degraded", deployment_id=deployment_id, error=str(exc)[:150])
        return True


async def _failure(redis: Redis, settings: Settings, deployment_id: int, now: datetime) -> int:
    try:
        return await breaker.record_failure(
            redis,
            deployment_id,
            threshold=settings.breaker_failure_threshold,
            base_cooldown_ms=settings.breaker_base_cooldown_ms,
            max_cooldown_ms=settings.breaker_max_cooldown_ms,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001
        log_event("breaker_record_failed", deployment_id=deployment_id, error=str(exc)[:150])
        return 0


async def _success(redis: Redis, deployment_id: int) -> None:
    try:
        await breaker.record_success(redis, deployment_id)
    except Exception as exc:  # noqa: BLE001
        log_event("breaker_record_failed", deployment_id=deployment_id, error=str(exc)[:150])


async def _acquire(redis: Redis, deployment_id: int, limit: int, ttl_ms: int) -> bool:
    try:
        return await concurrency.acquire(redis, deployment_id, limit, ttl_ms)
    except Exception as exc:  # noqa: BLE001  # without redis there is no way to cap concurrency, so allow
        log_event("concurrency_degraded", deployment_id=deployment_id, error=str(exc)[:150])
        return True


async def _release(redis: Redis, deployment_id: int) -> None:
    try:
        await concurrency.release(redis, deployment_id)
    except Exception as exc:  # noqa: BLE001
        log_event("concurrency_release_failed", deployment_id=deployment_id, error=str(exc)[:150])
