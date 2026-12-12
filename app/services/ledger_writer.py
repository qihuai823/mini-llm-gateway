from __future__ import annotations

import time
from datetime import datetime
from uuid import UUID

from app import metrics
from app.auth.virtual_key import Principal
from app.config import get_settings
from app.errors import ErrorCode
from app.observability import log_event
from app.providers.base import Usage
from app.store import repos
from app.store.db import get_sessionmaker
from app.store.spend import write_spend_log
from app.usage.ledger import LedgerEntry, LedgerWriteFailed
from app.usage.pricing import Price, compute_cost_micros


def build_entry(
    request_id: UUID,
    principal: Principal,
    *,
    status: str,
    alias: str | None,
    row: repos.DeploymentRow | None = None,
    stream: bool = False,
    attempts: int = 0,
    http_status: int | None = None,
    error_code: ErrorCode | None = None,
    usage: Usage | None = None,
    price: Price | None = None,
    incomplete: bool = False,
    ttft_ms: int | None = None,
    started: float | None = None,
    at: datetime | None = None,
    reserved_micros: int | None = None,
    bound_basis: str | None = None,
    estimated_input_tokens: int | None = None,
    output_bound_tokens: int | None = None,
) -> tuple[LedgerEntry, int]:
    cost = compute_cost_micros(usage, price, at) if usage is not None and price is not None else 0
    if usage is not None and price is None:
        log_event("pricing_missing", alias=alias, provider=row.provider if row else None)

    entry = LedgerEntry(
        request_id=request_id,
        org_id=principal.org_id,
        team_id=principal.team_id,
        api_key_id=principal.api_key_id,
        key_name=principal.key_name,
        alias=alias,
        deployment_id=row.deployment_id if row else None,
        provider=row.provider if row else None,
        upstream_model=row.upstream_model if row else None,
        stream=stream,
        attempts=attempts,
        status=status,
        http_status=http_status,
        error_code=error_code.value if error_code else None,
        input_tokens=usage.input_tokens if usage else 0,
        cached_tokens=usage.cached_tokens if usage else 0,
        output_tokens=usage.output_tokens if usage else 0,
        reasoning_tokens=usage.reasoning_tokens if usage else 0,
        usage_semantics=usage.semantics() if usage else {},
        estimated=bool(usage and usage.source == "estimated"),
        incomplete=incomplete,
        price_version_id=price.version_id if price else None,
        reserved_micros=reserved_micros,
        bound_basis=bound_basis,
        estimated_input_tokens=estimated_input_tokens,
        output_bound_tokens=output_bound_tokens,
        cost_micros=cost,
        currency=price.currency if price else "CNY",
        ttft_ms=ttft_ms,
        latency_ms=int((time.perf_counter() - started) * 1000) if started else None,
    )
    return entry, cost


async def record(request_id: UUID, principal: Principal, **fields: object) -> int:
    """Persists the row before returning. Raises LedgerWriteFailed when the ledger rejects it."""
    entry, cost = build_entry(request_id, principal, **fields)  # type: ignore[arg-type]  # keyword set is fixed above
    settings = get_settings()
    if not settings.spend_log_enabled:
        return cost
    try:
        await write_spend_log(get_sessionmaker(settings), entry.to_row())
    except Exception as exc:
        metrics.ledger_write_failures.inc()
        log_event("ledger.write_failed", request_id=str(entry.request_id), error=str(exc)[:200])
        raise LedgerWriteFailed(str(exc)) from exc
    return cost


async def record_quietly(request_id: UUID, principal: Principal, **fields: object) -> int:
    """For paths that are already returning an error: never let a ledger problem mask the real cause."""
    try:
        return await record(request_id, principal, **fields)
    except LedgerWriteFailed as exc:
        log_event("ledger.write_failed_for_rejection", request_id=str(request_id), error=str(exc)[:200])
        return 0


def note_overshoot(*, request_id: UUID, alias: str | None, reserved: int | None, actual: int) -> None:
    """Record when a settlement charged more than the request reserved.

    Option C of the budget design: the reservation is a conservative estimate, not a hard ceiling.
    A request whose real cost exceeds it is still served, but the difference is counted, logged and
    written to the ledger so the gap is visible instead of silent.
    """
    if reserved is None or actual <= reserved:
        return
    over = actual - reserved
    metrics.budget_overshoots.inc()
    metrics.budget_overshoot_micros.inc(over)
    log_event(
        "budget.overshoot",
        request_id=str(request_id),
        alias=alias,
        reserved_micros=reserved,
        actual_micros=actual,
        over_micros=over,
    )
