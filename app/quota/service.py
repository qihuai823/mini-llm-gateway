from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app import metrics
from app.auth.virtual_key import Principal
from app.config import Settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event
from app.providers.base import ChatRequest, Usage
from app.quota import budget as budget_module
from app.quota import ratelimit, reconcile
from app.quota.budget import Reservation, estimate_micros, spent_from_database, utc_now
from app.quota.keys import Budget
from app.redis_client import get_redis
from app.usage.bound import Unprovable, strict_bound
from app.usage.estimate import estimate_messages_tokens
from app.usage.pricing import Price, compute_cost_micros


async def acquire(
    session: AsyncSession,
    settings: Settings,
    principal: Principal,
    chat_request: ChatRequest,
    price: Price | None,
) -> Reservation | None:
    """Rate limit, then reserve budget. Raises before any upstream call so a rejection costs nothing.

    Three modes, and only `strict` claims a hard cap:

    * `off`    — no reservation, no rejection. Spend is still recorded by the ledger.
    * `admit`  — reserve a heuristic estimate; best effort, never a guarantee.
    * `strict` — reserve a provable upper bound, or reject with `budget_unevaluable`.
    """
    mode = settings.budget_enforcement
    if mode == "off":
        return None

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
    except Exception as exc:  # noqa: BLE001
        if mode == "strict":
            # Fail closed: without the limiter we cannot promise the admission path ran at all.
            raise _unevaluable("rate_limiter_unavailable", str(exc)) from exc
        log_event("ratelimit_degraded", error=str(exc)[:200])
    else:
        if not allowed:
            metrics.quota_rejections.labels(reason="rate_limited").inc()
            raise GatewayError(ErrorCode.rate_limited, f"rate limit of {settings.rate_limit_rpm}/min exceeded")

    budget = await budget_module.load_budget(session, principal.org_id, principal.team_id, principal.api_key_id)
    if budget is None:
        return None

    # Decision: with budget control on, a request we cannot price is rejected instead of being
    # reserved at zero (which silently disabled the budget entirely).
    if price is None:
        metrics.quota_rejections.labels(reason="price_missing").inc()
        raise _unevaluable("price_missing", "no active price row for this model")

    if mode == "strict":
        amount, basis, estimated_input, output_bound = await _strict_amount(redis, settings, price, chat_request)
    else:
        amount, basis, estimated_input, output_bound = _admit_amount(settings, price, chat_request, now)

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
    except Exception as exc:  # noqa: BLE001
        if mode == "strict":
            raise _unevaluable("counter_unavailable", str(exc)) from exc
        return await _degraded_check(session, budget, amount, exc)

    if reservation is None:
        if budget.action == "alert":
            log_event("budget_exceeded_alert_only", scope=budget.scope_type, scope_id=budget.scope_id)
            return None
        metrics.quota_rejections.labels(reason="budget_exceeded").inc()
        raise GatewayError(ErrorCode.budget_exceeded, "budget exhausted for this scope")

    if budget_module.soft_limit_hit(budget, amount):
        log_event("budget_soft_exceeded", scope=budget.scope_type, scope_id=budget.scope_id, amount_micros=amount)

    return replace(
        reservation,
        bound_basis=basis,
        estimated_input_tokens=estimated_input,
        output_bound_tokens=output_bound,
    )


async def _strict_amount(
    redis: Redis, settings: Settings, price: Price, chat_request: ChatRequest
) -> tuple[int, str, int, int]:
    healthy, reason = await reconcile.health(redis, settings)
    if not healthy:
        # Periodic reconciliation is not an admission check; when it is stale the counters may have
        # drifted low, so `strict` refuses instead of guessing.
        raise _unevaluable(reason, "budget counters are not trustworthy right now")

    try:
        bound = strict_bound(
            price,
            [dict(message) for message in chat_request.messages],
            [dict(tool) for tool in chat_request.tools] if chat_request.tools else None,
            chat_request.max_tokens,
            chat_request.n,
        )
    except Unprovable as exc:
        raise _unevaluable(exc.reason, exc.detail) from exc

    total_output = bound.output_tokens + bound.reasoning_tokens
    usage = Usage(
        input_tokens=bound.input_tokens,
        cached_tokens=0,
        # `billable_split` treats reasoning as a subset of output (true for vendor usage), so the
        # bound is expressed the same way: visible + reasoning, with reasoning marked as a subset.
        # Passing them disjoint silently dropped the reasoning cost.
        output_tokens=total_output,
        reasoning_tokens=bound.reasoning_tokens,
    )
    # Deliberately NOT clamped by `max_reserve_micros`: clamping would make the bound a lie.
    amount = compute_cost_micros(usage, price, datetime.now(UTC))
    return amount, bound.basis, bound.input_tokens, total_output


def _admit_amount(
    settings: Settings, price: Price, chat_request: ChatRequest, now: datetime
) -> tuple[int, str, int, int]:
    amount = estimate_micros(price, chat_request, settings, now)
    estimated_input = estimate_messages_tokens(list(chat_request.messages))
    requested = chat_request.max_tokens or settings.default_max_tokens
    output_bound = requested + settings.reasoning_reserve_tokens
    return amount, "heuristic", estimated_input, output_bound


def _unevaluable(reason: str, detail: str) -> GatewayError:
    log_event("budget.unevaluable", reason=reason, detail=detail[:200])
    metrics.quota_rejections.labels(reason=reason).inc()
    return GatewayError(
        ErrorCode.budget_unevaluable,
        f"budget enforcement cannot evaluate this request ({reason})",
    )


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
