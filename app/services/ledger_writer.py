from __future__ import annotations

import time
from uuid import UUID

from app.auth.virtual_key import Principal
from app.config import get_settings
from app.errors import ErrorCode
from app.observability import log_event
from app.providers.base import Usage
from app.store import repos
from app.usage.ledger import LedgerEntry, get_ledger
from app.usage.pricing import Price, compute_cost_micros


def record(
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
) -> int:
    cost = compute_cost_micros(usage, price) if usage is not None and price is not None else 0
    if usage is not None and price is None:
        log_event("pricing_missing", alias=alias, provider=row.provider if row else None)

    settings = get_settings()
    if not settings.spend_log_enabled:
        return cost

    get_ledger(settings).record(
        LedgerEntry(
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
            cost_micros=cost,
            currency=price.currency if price else "CNY",
            ttft_ms=ttft_ms,
            latency_ms=int((time.perf_counter() - started) * 1000) if started else None,
        )
    )
    return cost
