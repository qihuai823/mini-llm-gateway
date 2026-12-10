from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.auth.virtual_key import Principal
from app.config import Settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event
from app.providers.base import ChatRequest
from app.quota import budget as budget_module
from app.quota import ratelimit
from app.quota.budget import Reservation, estimate_micros, spent_from_database, utc_now
from app.quota.keys import Budget
from app.redis_client import get_redis
from app.usage.pricing import Price


async def acquire(
    session: AsyncSession,
    settings: Settings,
    principal: Principal,
    chat_request: ChatRequest,
    price: Price | None,
) -> Reservation | None:
    """Rate limit, then reserve budget. Raises before any upstream call so a rejection costs nothing."""
    now = utc_now()
    redis = get_redis(settings)

    try:
        allowed = await ratelimit.allow(
            redis,
            principal.api_key_id,
            limit=settings.rate_limit_rpm,
            window_seconds=settings.rate_limit_window_s,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001  # redis outage must not take the whole gateway down
        log_event("ratelimit_degraded", error=str(exc)[:200])
    else:
        if not allowed:
            metrics.quota_rejections.labels(reason="rate_limited").inc()
            raise GatewayError(ErrorCode.rate_limited, f"rate limit of {settings.rate_limit_rpm}/min exceeded")

    budget = await budget_module.load_budget(session, principal.org_id, principal.team_id, principal.api_key_id)
    if budget is None:
        return None

    amount = estimate_micros(price, chat_request, settings)
    if amount <= 0:
        return None

    try:
        reservation = await budget_module.reserve(
            redis,
            budget,
            amount,
            ttl_ms=settings.reserve_ttl_s * 1000,
            now=now,
        )
    except Exception as exc:  # noqa: BLE001  # fall back to a slower but correct check
        return await _degraded_check(session, budget, amount, exc)

    if reservation is None:
        if budget.action == "alert":
            log_event("budget_exceeded_alert_only", scope=budget.scope_type, scope_id=budget.scope_id)
            return None
        metrics.quota_rejections.labels(reason="budget_exceeded").inc()
        raise GatewayError(ErrorCode.budget_exceeded, "budget exhausted for this scope")

    if budget_module.soft_limit_hit(budget, amount):
        log_event("budget_soft_exceeded", scope=budget.scope_type, scope_id=budget.scope_id, amount_micros=amount)

    return reservation


async def _degraded_check(session: AsyncSession, budget: Budget, amount: int, exc: Exception) -> Reservation | None:
    spent = await spent_from_database(session, budget)
    log_event("budget_degraded", spent_micros=spent, error=str(exc)[:200])
    if spent + amount > budget.limit_micros and budget.action == "block":
        metrics.quota_rejections.labels(reason="budget_exceeded_degraded").inc()
        raise GatewayError(ErrorCode.budget_exceeded, "budget exhausted (degraded check)")
    return None


async def settle(settings: Settings, reservation: Reservation | None, actual_micros: int) -> None:
    if reservation is None or reservation.amount_micros <= 0:
        return
    try:
        await budget_module.settle(get_redis(settings), reservation, actual_micros)
    except Exception as exc:  # noqa: BLE001  # a failed settle leaves a TTL-bounded reservation, never a wrong ledger
        log_event("budget_settle_failed", error=str(exc)[:200])
