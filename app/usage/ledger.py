from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    request_id: UUID
    org_id: int
    team_id: int
    api_key_id: int
    key_name: str
    alias: str | None
    deployment_id: int | None
    provider: str | None
    upstream_model: str | None
    stream: bool
    attempts: int
    status: str
    http_status: int | None
    error_code: str | None
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    usage_semantics: dict[str, Any] | None = None
    estimated: bool = False
    incomplete: bool = False
    price_version_id: int | None = None
    # What the request reserved before it ran. `cost_micros - reserved_micros` is the overshoot: positive
    # means the reservation was too small and the budget counter went past its limit.
    reserved_micros: int | None = None
    # How the reserved amount was obtained: "heuristic" (admit) or "bytes" (strict).
    bound_basis: str | None = None
    estimated_input_tokens: int | None = None
    output_bound_tokens: int | None = None
    cost_micros: int = 0
    currency: str = "CNY"
    ttft_ms: int | None = None
    latency_ms: int | None = None

    def to_row(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "org_id": self.org_id,
            "team_id": self.team_id,
            "api_key_id": self.api_key_id,
            "key_name": self.key_name,
            "alias": self.alias,
            "deployment_id": self.deployment_id,
            "provider": self.provider,
            "upstream_model": self.upstream_model,
            "stream": self.stream,
            "attempts": self.attempts,
            "status": self.status,
            "http_status": self.http_status,
            "error_code": self.error_code,
            "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "usage_semantics": self.usage_semantics or {},
            "estimated": self.estimated,
            "incomplete": self.incomplete,
            "price_version_id": self.price_version_id,
            "reserved_micros": self.reserved_micros,
            "bound_basis": self.bound_basis,
            "estimated_input_tokens": self.estimated_input_tokens,
            "output_bound_tokens": self.output_bound_tokens,
            "cost_micros": self.cost_micros,
            "currency": self.currency,
            "ttft_ms": self.ttft_ms,
            "latency_ms": self.latency_ms,
        }


class LedgerWriteFailed(Exception):
    """The ledger refused the row. A success response must not be returned after this."""
