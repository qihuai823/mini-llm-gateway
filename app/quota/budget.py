from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.providers.base import ChatRequest, Usage
from app.quota.keys import Budget, reserved_key, spent_key, tickets_key, window_start
from app.quota.lua import RESERVE_SCRIPT, SETTLE_SCRIPT
from app.store.repos import load_budget_rows
from app.store.spend import sum_cost_since
from app.usage.estimate import estimate_messages_tokens
from app.usage.pricing import Price, compute_cost_micros

SCOPE_PRIORITY = {"key": 0, "team": 1, "org": 2}


@dataclass(slots=True)
class Reservation:
    budget: Budget
    amount_micros: int
    ticket_id: str
    degraded: bool = False
    # How the amount was produced: "heuristic" (admit, an estimate) or "bytes" (strict, a proof).
    bound_basis: str | None = None
    estimated_input_tokens: int | None = None
    output_bound_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    reservation: Reservation | None
    exceeded: bool
    soft_exceeded: bool
    degraded: bool


def estimate_micros(
    price: Price | None, chat_request: ChatRequest, settings: Settings, at: datetime | None = None
) -> int:
    """Upper bound for the reservation.

    Goes through the same pricing function as the final charge, so a peak-window multiplier is
    applied here too. Computing it by hand once let a peak request reserve half of what it spent.
    """
    if price is None:
        return 0
    est_input = estimate_messages_tokens(list(chat_request.messages))
    # `max_tokens` does not bound reasoning tokens, which are billed as output (measured 64-228
    # reasoning tokens for max_tokens=1). Reserve for both, or the settlement routinely overshoots.
    est_output = (chat_request.max_tokens or settings.default_max_tokens) + settings.reasoning_reserve_tokens
    worst_case = Usage(input_tokens=est_input, cached_tokens=0, output_tokens=est_output, reasoning_tokens=0)
    return min(compute_cost_micros(worst_case, price, at or utc_now()), settings.max_reserve_micros)


async def load_budget(session: AsyncSession, org_id: int, team_id: int, api_key_id: int) -> Budget | None:
    """Most specific window wins: key, then team, then org."""
    scopes = [("key", api_key_id), ("team", team_id), ("org", org_id)]
    rows = await load_budget_rows(session, org_id=org_id, team_id=team_id, api_key_id=api_key_id)
    if not rows:
        return None

    best = min(
        (row for row in rows if (row.scope_type, row.scope_id) in scopes),
        key=lambda row: SCOPE_PRIORITY[row.scope_type],
        default=None,
    )
    if best is None:
        return None
    return to_budget(best)


def to_budget(row: Any) -> Budget:
    """Map a budget row (ORM or duck-typed) to the frozen dataclass used by the quota layer."""
    return Budget(
        scope_type=row.scope_type,
        scope_id=row.scope_id,
        period=row.period,  # constrained by the schema comment, not by an enum
        limit_micros=row.limit_micros,
        soft_limit_micros=row.soft_limit_micros,
        action=row.action,
        reset_at=row.reset_at,
    )


async def reserve(
    redis: Redis,
    budget: Budget,
    amount_micros: int,
    *,
    ttl_ms: int,
    now: datetime,
) -> Reservation | None:
    if amount_micros <= 0:
        return Reservation(budget=budget, amount_micros=0, ticket_id="noop")

    ticket_id = uuid4().hex
    expires_at = int(now.timestamp() * 1000) + ttl_ms
    member = f"{ticket_id}:{amount_micros}"
    result = await redis.eval(
        RESERVE_SCRIPT,
        3,
        spent_key(budget),
        reserved_key(budget),
        tickets_key(budget),
        budget.limit_micros,
        amount_micros,
        expires_at,
        member,
    )
    if int(result) < 0:
        return None
    return Reservation(budget=budget, amount_micros=amount_micros, ticket_id=ticket_id)


async def settle(redis: Redis, reservation: Reservation, actual_micros: int) -> int:
    """Applies the actual charge once. A second call for the same ticket is a no-op."""
    if reservation.amount_micros <= 0:
        return 0
    member = f"{reservation.ticket_id}:{reservation.amount_micros}"
    result = await redis.eval(
        SETTLE_SCRIPT,
        3,
        spent_key(reservation.budget),
        reserved_key(reservation.budget),
        tickets_key(reservation.budget),
        reservation.amount_micros,
        max(actual_micros, 0),
        member,
    )
    if int(result) < 0:
        return 0
    return actual_micros


async def release(redis: Redis, reservation: Reservation) -> None:
    """Refund the whole reservation without charging anything."""
    await settle(redis, reservation, 0)


async def spent_from_database(session: AsyncSession, budget: Budget) -> int:
    return await sum_cost_since(
        session,
        since=window_start(budget),
        org_id=budget.scope_id if budget.scope_type == "org" else None,
        team_id=budget.scope_id if budget.scope_type == "team" else None,
        api_key_id=budget.scope_id if budget.scope_type == "key" else None,
    )


async def rebuild(redis: Redis, session: AsyncSession, budget: Budget) -> int:
    """Overwrite the cached spend from the ledger. Idempotent, unlike an incrementing write-back."""
    total = await spent_from_database(session, budget)
    await redis.set(spent_key(budget), total)
    return total


async def sweep_expired_tickets(redis: Redis, now: datetime) -> int:
    """Releases reservations whose request died before settling, so the budget cannot lock up."""
    released = 0
    now_ms = int(now.timestamp() * 1000)
    async for key in redis.scan_iter(match="budget:tickets:*", count=200):
        expired = await redis.zrangebyscore(key, "-inf", now_ms, start=0, num=200)
        for entry in expired:
            if not isinstance(entry, str):
                continue
            ticket_id, _, amount = entry.partition(":")
            if not amount.isdigit():
                await redis.zrem(key, entry)
                continue
            reserved_counter = key.replace("budget:tickets:", "budget:reserved:")
            remaining = await redis.decrby(reserved_counter, int(amount))
            if remaining < 0:
                await redis.set(reserved_counter, 0)
            await redis.zrem(key, entry)
            released += 1
    return released


def soft_limit_hit(budget: Budget, observed_micros: int) -> bool:
    soft = budget.soft_limit_micros
    return soft is not None and observed_micros >= soft and observed_micros < budget.limit_micros


def utc_now() -> datetime:
    return datetime.now(UTC)
