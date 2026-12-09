from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.observability import log_event
from app.store.db import get_sessionmaker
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


class SpendLedger:
    """Buffers ledger rows and writes them in batches. Failure to flush never fails the request."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], batch_size: int, flush_ms: int) -> None:
        self._sessionmaker = sessionmaker
        self._batch_size = max(batch_size, 1)
        self._flush_interval = max(flush_ms, 10) / 1000
        self._buffer: list[LedgerEntry] = []
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        await self.flush()

    def record(self, entry: LedgerEntry) -> None:
        self._buffer.append(entry)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._flush_interval)
            await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            if not self._buffer:
                return
            batch = self._buffer[: self._batch_size]
            self._buffer = self._buffer[self._batch_size :]

        try:
            async with self._sessionmaker() as session:
                await session.execute(insert(SpendLog), [entry.to_row() for entry in batch])
                await session.commit()
        except Exception as exc:
            self.dropped += len(batch)
            log_event("ledger.flush_failed", rows=len(batch), dropped_total=self.dropped, error=str(exc)[:200])


_ledger: SpendLedger | None = None


def get_ledger(settings: Settings) -> SpendLedger:
    global _ledger
    if _ledger is None:
        _ledger = SpendLedger(
            sessionmaker=get_sessionmaker(settings),
            batch_size=settings.spend_log_batch_size,
            flush_ms=settings.spend_log_flush_ms,
        )
    return _ledger


async def start_ledger(settings: Settings) -> None:
    get_ledger(settings).start()


async def stop_ledger() -> None:
    global _ledger
    if _ledger is not None:
        await _ledger.stop()
        _ledger = None
