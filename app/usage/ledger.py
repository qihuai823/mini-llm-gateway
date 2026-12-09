from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.observability import log_event
from app.store.models import SpendLog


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
            "cost_micros": self.cost_micros,
            "currency": self.currency,
            "ttft_ms": self.ttft_ms,
            "latency_ms": self.latency_ms,
        }


class LedgerWriteFailed(Exception):
    """The ledger refused the row. A success response must not be returned after this."""


async def write_entry(sessionmaker: async_sessionmaker[AsyncSession], entry: LedgerEntry) -> None:
    """Writes one row durably before the caller reports success.

    Batching was tried first and measured: turning the ledger off changed throughput only within
    noise, so the durability it cost bought nothing. A row is now on disk before the client hears 200.
    """
    try:
        async with sessionmaker() as session:
            await session.execute(_insert_statement(entry))
            await session.commit()
    except Exception as exc:
        log_event("ledger.write_failed", request_id=str(entry.request_id), error=str(exc)[:200])
        raise LedgerWriteFailed(str(exc)) from exc


def _insert_statement(entry: LedgerEntry) -> Any:
    # A retried request can arrive with the same id; the first row wins and the retry is a no-op.
    return pg_insert(SpendLog).values(**entry.to_row()).on_conflict_do_nothing(index_elements=["request_id"])


async def write_batch(sessionmaker: async_sessionmaker[AsyncSession], entries: list[LedgerEntry]) -> None:
    """Only used by maintenance scripts; the request path writes single rows."""
    if not entries:
        return
    async with sessionmaker() as session:
        await session.execute(insert(SpendLog), [entry.to_row() for entry in entries])
        await session.commit()
