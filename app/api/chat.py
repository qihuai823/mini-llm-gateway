from __future__ import annotations

import json
import random
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.chat_stream import stream_response
from app.auth.key_cache import KeyCache
from app.auth.virtual_key import Principal, hash_key, parse_bearer, to_principal
from app.config import Settings, get_settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event
from app.providers.base import ChatRequest
from app.providers.registry import get_adapter
from app.providers.transport import UpstreamResponse
from app.quota.budget import Reservation
from app.quota.service import acquire as acquire_quota
from app.quota.service import settle as settle_quota
from app.routing.fallback import order_candidates
from app.schemas.chat import ChatCompletionBody, parse_body, read_json, to_chat_request
from app.services.chat import (
    call_upstream,
    estimated_usage,
    extracted_text,
    price_for,
    resolve_target,
    usage_of,
)
from app.services.dispatch import run_with_fallback
from app.services.ledger_writer import note_overshoot, record, record_quietly
from app.store import repos
from app.store.db import get_sessionmaker
from app.usage.ledger import LedgerWriteFailed
from app.usage.pricing import Price

router = APIRouter()

_cache: KeyCache | None = None
_rng = random.Random()  # noqa: S311  # weighted load balancing, not cryptography


def key_cache(settings: Settings) -> KeyCache:
    global _cache
    if _cache is None:
        _cache = KeyCache(settings.key_cache_local_ttl_s, settings.key_cache_local_size)
    return _cache


def reset_key_cache() -> None:
    """Tests swap keys between cases; a cached principal would outlive its own revocation."""
    if _cache is not None:
        _cache.clear()


async def authenticate(request: Request, settings: Settings, session: AsyncSession) -> Principal:
    token = parse_bearer(request.headers.get("authorization"))
    digest = hash_key(token)

    cached = key_cache(settings).get(digest)
    if cached is not None:
        return cached

    record = await repos.fetch_key_record(session, digest)
    if record is None:
        raise GatewayError(ErrorCode.invalid_api_key, "invalid API key")

    principal = to_principal(record)
    key_cache(settings).put(digest, principal)
    return principal


@router.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    settings = get_settings()
    started = time.perf_counter()
    started_at = datetime.now(UTC)
    request_id: UUID = getattr(request.state, "request_id", None) or uuid4()
    sessionmaker = get_sessionmaker(settings)

    async with sessionmaker() as session:
        principal = await authenticate(request, settings, session)
        body = parse_body(await read_json(request, settings))
        chat_request = to_chat_request(body, request.headers.get("idempotency-key"))

        try:
            _, deployments, price = await resolve_target(session, principal, body.model)
        except GatewayError as exc:
            await record_quietly(
                request_id,
                principal,
                status="rejected",
                alias=body.model,
                http_status=exc.http_status,
                error_code=exc.code,
                started=started,
                at=started_at,
            )
            raise

        try:
            reservation = await acquire_quota(session, settings, principal, chat_request, price)
        except GatewayError as exc:
            await record_quietly(
                request_id,
                principal,
                status="rejected",
                alias=body.model,
                http_status=exc.http_status,
                error_code=exc.code,
                started=started,
                at=started_at,
            )
            raise

    sequence = order_candidates(deployments, _rng)
    priced_row = deployments[0]
    if not sequence:
        error = GatewayError(ErrorCode.no_healthy_deployment, "no deployment available")
        await record_quietly(
            request_id,
            principal,
            status="rejected",
            alias=body.model,
            http_status=error.http_status,
            error_code=error.code,
            started=started,
            at=started_at,
        )
        raise error

    try:
        if body.stream:
            return await stream_response(
                request,
                settings,
                request_id,
                principal,
                body,
                chat_request,
                sequence,
                price,
                started,
                reservation,
                priced_row,
                started_at,
            )
        return await complete_response(
            request,
            settings,
            request_id,
            principal,
            body,
            chat_request,
            sequence,
            price,
            started,
            reservation,
            priced_row,
            started_at,
        )
    except GatewayError as exc:
        await settle_quota(settings, reservation, 0)
        await record_quietly(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            # Without the row, a failed request cannot be attributed to a vendor at all.
            row=getattr(exc, "deployment", None),
            stream=body.stream,
            attempts=exc.attempts,
            http_status=exc.http_status,
            error_code=exc.code,
            started=started,
            at=started_at,
        )
        raise


async def complete_response(
    request: Request,
    settings: Settings,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    chat_request: ChatRequest,
    sequence: list[repos.DeploymentRow],
    price: Price | None,
    started: float,
    reservation: Reservation | None,
    priced_row: repos.DeploymentRow,
    started_at: datetime,
) -> Response:
    async def attempt(row: repos.DeploymentRow) -> tuple[UpstreamResponse, int]:
        return await call_upstream(request, settings, row, chat_request, max_attempts=1)

    outcome, row, attempts = await run_with_fallback(settings, sequence, attempt)
    response, _ = outcome
    if (row.provider, row.upstream_model) != (priced_row.provider, priced_row.upstream_model):
        price = await price_for(settings, row.provider, row.upstream_model) or price

    adapter = get_adapter(row.provider)
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError as exc:
        error = GatewayError(ErrorCode.upstream_error, "upstream returned invalid JSON", attempts=attempts)
        raise error from exc

    # Echo the alias the caller asked for, not the vendor's model name (gap: clients key
    # accounting and routing on this field, and the alias is the gateway's abstraction).
    if isinstance(payload, dict) and "model" in payload:
        payload["model"] = body.model

    fallback = estimated_usage(chat_request, extracted_text(payload))
    usage = usage_of(adapter, payload, fallback)

    try:
        cost_micros = await record(
            request_id,
            principal,
            status="success",
            alias=body.model,
            row=row,
            attempts=attempts,
            http_status=200,
            usage=usage,
            price=price,
            started=started,
            at=started_at,
            reserved_micros=reservation.amount_micros if reservation else None,
            bound_basis=reservation.bound_basis if reservation else None,
            estimated_input_tokens=reservation.estimated_input_tokens if reservation else None,
            output_bound_tokens=reservation.output_bound_tokens if reservation else None,
        )
        note_overshoot(
            request_id=request_id,
            alias=body.model,
            reserved=reservation.amount_micros if reservation else None,
            actual=cost_micros,
        )
    except LedgerWriteFailed as exc:
        # The upstream call already happened and is already paid for. Reporting success here would
        # mean serving traffic with no record of it, so fail closed and leave a trace for recovery.
        log_event(
            "unbilled_request",
            request_id=str(request_id),
            team_id=principal.team_id,
            alias=body.model,
            deployment_id=row.deployment_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            error=str(exc)[:200],
        )
        raise GatewayError(ErrorCode.internal_error, "request succeeded but could not be billed") from exc

    await settle_quota(settings, reservation, cost_micros)
    log_event(
        "chat.completed",
        team_id=principal.team_id,
        alias=body.model,
        deployment_id=row.deployment_id,
        provider=row.provider,
        attempts=attempts,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        estimated=usage.source == "estimated",
    )
    return JSONResponse(content=payload)
