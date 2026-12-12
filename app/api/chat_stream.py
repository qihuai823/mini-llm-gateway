from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from app import metrics
from app.auth.virtual_key import Principal
from app.config import Settings, get_settings
from app.errors import ErrorCode, GatewayError, map_upstream, scrub_upstream_message
from app.observability import log_event
from app.providers.base import ChatRequest, ProviderAdapter, UpstreamTimeout, UpstreamUnavailable
from app.providers.registry import get_adapter
from app.providers.transport import Transport, UpstreamStream
from app.quota.budget import Reservation
from app.quota.service import settle as settle_quota
from app.schemas.chat import ChatCompletionBody
from app.services.chat import build_call, estimated_usage, message_from_payload, price_for, timeouts_for
from app.services.dispatch import run_with_fallback
from app.services.ledger_writer import note_overshoot, record_quietly
from app.store import repos
from app.stream.relay import StreamState, relay
from app.usage.pricing import Price

# Detached billing tasks are kept referenced until they finish; a bare create_task can be collected.
_FINISH_TASKS: set[asyncio.Task[None]] = set()


async def stream_response(
    request: Request,
    settings: Settings,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    chat_request: ChatRequest,
    sequence: list[repos.DeploymentRow],
    price: Price | None,
    started: float,
    reservation: Reservation | None = None,
    priced_row: repos.DeploymentRow | None = None,
    started_at: datetime | None = None,
) -> Response:
    transport = Transport(request.app.state.http)

    async def open_attempt(row: repos.DeploymentRow) -> UpstreamStream:
        call = build_call(settings, row, chat_request)
        try:
            upstream = await transport.open_stream(call, timeouts=timeouts_for(row.timeouts, settings))
        except UpstreamTimeout as exc:
            error = GatewayError(
                ErrorCode.upstream_timeout,
                scrub_upstream_message(str(exc)) or "upstream timeout",
                attempts=1,
            )
            raise error from exc
        except UpstreamUnavailable as exc:
            error = GatewayError(
                ErrorCode.upstream_error,
                scrub_upstream_message(str(exc)) or "upstream unavailable",
                attempts=1,
            )
            raise error from exc

        if upstream.status != 200:
            error = GatewayError(
                map_upstream(row.provider, upstream.status),
                message_from_payload(upstream.body),
                attempts=1,
            )
            raise error
        return upstream

    upstream, row, attempts = await run_with_fallback(settings, sequence, open_attempt)
    if priced_row is None or (row.provider, row.upstream_model) != (priced_row.provider, priced_row.upstream_model):
        price = await price_for(settings, row.provider, row.upstream_model) or price

    adapter = get_adapter(row.provider)
    state = StreamState()
    total_s = timeouts_for(row.timeouts, settings).total_s

    def _spawn_finish() -> asyncio.Task[None]:
        """Billing must survive the request task being cancelled.

        When the client disconnects, Starlette cancels the response task; every `await` inside the
        generator's finally then raises CancelledError immediately, so an inline ledger write never
        completes and the request is billed nowhere. Running the write in its own task, and only
        shielding the wait for it, lets it finish after the response is gone.
        """
        task = asyncio.create_task(
            _finish(
                upstream,
                adapter,
                state,
                chat_request,
                request_id,
                principal,
                body,
                row,
                price,
                started,
                reservation,
                started_at,
                attempts,
            )
        )
        _FINISH_TASKS.add(task)
        task.add_done_callback(_FINISH_TASKS.discard)
        return task

    async def generate() -> AsyncIterator[bytes]:
        try:
            async for chunk in relay(upstream.chunks, request, started, state, total_s, alias=body.model):
                yield chunk
        except asyncio.CancelledError:
            # Cancellation is how a client disconnect usually surfaces here.
            state.aborted = True
            raise
        except Exception as exc:  # noqa: BLE001  # the response has already started
            # A truncated stream with no error is indistinguishable from success for the caller.
            # OpenAI clients need an explicit error event to tell the two apart.
            log_event(
                "stream.upstream_failed",
                request_id=str(request_id),
                provider=row.provider,
                error=str(exc)[:200],
            )
            yield error_frame(request_id, scrub_upstream_message(str(exc)) or "upstream stream failed")
            state.aborted = True
        finally:
            task = _spawn_finish()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                log_event("stream.finish_detached", request_id=str(request_id))
                raise

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
    )


async def _finish(
    upstream: UpstreamStream,
    adapter: ProviderAdapter,
    state: StreamState,
    chat_request: ChatRequest,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    row: repos.DeploymentRow,
    price: Price | None,
    started: float,
    reservation: Reservation | None,
    started_at: datetime | None = None,
    attempts: int = 1,
) -> None:
    try:
        await upstream.close()
    except Exception as exc:  # noqa: BLE001  # closing a dead stream must never fail the ledger write
        log_event("stream.close_failed", error=str(exc)[:200])

    if state.aborted:
        metrics.stream_cancellations.inc()

    usage = (
        adapter.normalize_usage(state.usage)
        if state.usage is not None
        else estimated_usage(chat_request, state.billable_text)
    )
    if state.timed_out:
        status = "timeout"
    elif state.aborted:
        status = "cancelled"
    else:
        status = "success"
    cost_micros = await record_quietly(
        request_id,
        principal,
        status=status,
        alias=body.model,
        row=row,
        stream=True,
        attempts=attempts,
        http_status=200,
        usage=usage,
        price=price,
        incomplete=state.aborted or not state.finished,
        ttft_ms=state.ttft_ms,
        started=started,
        at=started_at,
        reserved_micros=reservation.amount_micros if reservation else None,
        bound_basis=reservation.bound_basis if reservation else None,
        estimated_input_tokens=reservation.estimated_input_tokens if reservation else None,
        output_bound_tokens=reservation.output_bound_tokens if reservation else None,
    )
    await settle_quota(get_settings(), reservation, cost_micros)
    note_overshoot(
        request_id=request_id,
        alias=body.model,
        reserved=reservation.amount_micros if reservation else None,
        actual=cost_micros,
    )
    log_event(
        "chat.stream_finished",
        team_id=principal.team_id,
        alias=body.model,
        events=state.events,
        aborted=state.aborted,
        finished=state.finished,
        ttft_ms=state.ttft_ms,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        estimated=usage.source == "estimated",
    )


def error_frame(request_id: UUID, message: str) -> bytes:
    """An SSE frame carrying an OpenAI-shaped error, so a mid-stream failure is not silent."""
    body = {"error": {"message": message, "type": "api_error", "code": "upstream_error", "request_id": request_id.hex}}
    return f"data: {json.dumps(body, ensure_ascii=False, separators=(',', ':'))}\n\n".encode()
