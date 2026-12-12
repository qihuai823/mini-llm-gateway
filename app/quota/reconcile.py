"""Reconciliation between the Redis spend counters and the ledger.

The counters can drift low: if the process dies after the ledger row is written but before the
settlement runs, that spend never reaches Redis. This module rebuilds `spent` from the ledger, which
is the source of truth.

It rebuilds only `budget:spent:*`. In-flight reservations live in `budget:reserved:*` / the ticket
ZSET and are never touched, so an atomic reservation cannot be destroyed by a rebuild.

Residual race: a settlement that lands between the ledger read and the Redis write is overwritten by
the rebuild. The next cycle repairs it, which is why this is "eventually reconciled" and not a
substitute for admission-time checks.
"""

from __future__ import annotations

import time

from redis.asyncio import Redis

from app.config import Settings
from app.observability import log_event
from app.quota import budget as budget_module
from app.store import repos
from app.store.db import get_sessionmaker

RECONCILED_AT_KEY = "budget:reconciled_at"
RECONCILE_STATE_KEY = "budget:reconcile_state"


async def reconcile_all(settings: Settings, redis: Redis) -> int:
    """Rebuild every budget counter from the ledger. Returns how many were reconciled."""
    async with get_sessionmaker(settings)() as session:
        budgets = await repos.all_budgets(session)
        reconciled = 0
        for row in budgets:
            budget = budget_module.to_budget(row)
            try:
                await budget_module.rebuild(redis, session, budget)
                reconciled += 1
            except Exception as exc:  # noqa: BLE001  # one broken scope must not stop the rest
                log_event("budget.reconcile_scope_failed", scope=budget.scope_type, error=str(exc)[:200])

    now = int(time.time())
    await redis.set(RECONCILED_AT_KEY, now)
    await redis.set(RECONCILE_STATE_KEY, "ok")
    return reconciled


async def mark_failed(redis: Redis, error: str) -> None:
    try:
        await redis.set(RECONCILE_STATE_KEY, f"failed: {error[:120]}")
    except Exception as exc:  # noqa: BLE001  # a broken Redis is the failure we are reporting
        log_event("budget.reconcile_state_failed", error=str(exc)[:150])


async def health(redis: Redis, settings: Settings, *, now_s: float | None = None) -> tuple[bool, str]:
    """Whether `strict` may trust the counters right now."""
    now = time.time() if now_s is None else now_s
    try:
        state = await redis.get(RECONCILE_STATE_KEY)
        raw = await redis.get(RECONCILED_AT_KEY)
    except Exception:  # noqa: BLE001
        return False, "counter_unavailable"

    if state not in (None, b"ok", "ok"):
        return False, "reconcile_failed"
    if raw is None:
        return False, "never_reconciled"
    try:
        last = int(raw)
    except (TypeError, ValueError):
        return False, "never_reconciled"

    # Two intervals of slack: one missed cycle is tolerated, a stalled loop is not.
    if now - last > settings.budget_rebuild_interval_s * 2:
        return False, "reconciliation_stale"
    return True, "ok"
