from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.key_cache import KeyCache
from app.auth.virtual_key import Principal, hash_key, parse_bearer, to_principal
from app.config import Settings, get_settings
from app.crypto import decrypt
from app.errors import (
    ErrorCode,
    GatewayError,
    map_upstream,
    parse_retry_after,
    scrub_upstream_message,
    should_retry_status,
)
from app.observability import log_event
from app.providers.base import (
    ChatRequest,
    ProviderAdapter,
    Timeouts,
    UpstreamTimeout,
    UpstreamUnavailable,
    Usage,
)
from app.providers.registry import UnknownProvider, get_adapter
from app.providers.transport import Transport, UpstreamResponse
from app.routing.selector import Candidate, NoCandidate, pick
from app.store import repos
from app.store.db import get_sessionmaker
from app.stream.relay import StreamState, relay
from app.usage.estimate import estimate_messages_tokens, estimate_tokens
from app.usage.ledger import LedgerEntry, get_ledger
from app.usage.pricing import Price, compute_cost_micros

router = APIRouter()

_cache: KeyCache | None = None
_rng = random.Random()  # noqa: S311  # weighted load balancing, not cryptography


class Message(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[dict[str, Any]] | None = None


class ChatCompletionBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str
    messages: list[Message]
    stream: bool = False
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = None
    top_p: float | None = None
    stop: str | list[str] | None = None
    user: str | None = None


def key_cache(settings: Settings) -> KeyCache:
    global _cache
    if _cache is None:
        _cache = KeyCache(settings.key_cache_local_ttl_s, settings.key_cache_local_size)
    return _cache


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


async def read_json(request: Request, settings: Settings) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > settings.request_max_bytes:
        raise GatewayError(ErrorCode.payload_too_large, "request body too large")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GatewayError(ErrorCode.invalid_json, f"invalid JSON at position {exc.pos}") from exc
    if not isinstance(payload, dict):
        raise GatewayError(ErrorCode.invalid_request, "request body must be a JSON object")
    return payload


def parse_body(payload: dict[str, Any]) -> ChatCompletionBody:
    try:
        return ChatCompletionBody.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"])
        raise GatewayError(ErrorCode.invalid_request, f"{location}: {first['msg']}") from exc


def to_chat_request(body: ChatCompletionBody) -> ChatRequest:
    stop: tuple[str, ...] | None = None
    if isinstance(body.stop, str):
        stop = (body.stop,)
    elif isinstance(body.stop, list):
        stop = tuple(body.stop)
    return ChatRequest(
        alias=body.model,
        messages=tuple(message.model_dump(exclude_none=True) for message in body.messages),
        stream=body.stream,
        max_tokens=body.max_tokens,
        temperature=body.temperature,
        top_p=body.top_p,
        stop=stop,
    )


def timeouts_for(raw: dict[str, object], settings: Settings) -> Timeouts:
    return Timeouts(
        connect_s=_seconds(raw, "connect_ms", settings.connect_timeout_ms),
        ttfb_s=_seconds(raw, "ttfb_ms", settings.ttfb_timeout_ms),
        idle_s=_seconds(raw, "idle_ms", settings.idle_timeout_ms),
        total_s=_seconds(raw, "total_ms", settings.total_timeout_ms),
    )


def _seconds(raw: dict[str, object], key: str, fallback_ms: int) -> float:
    value = raw.get(key, fallback_ms)
    return float(value) / 1000 if isinstance(value, int | float) else fallback_ms / 1000


def message_from_payload(raw: bytes) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return scrub_upstream_message(raw.decode("utf-8", "replace")) or "upstream error"
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return scrub_upstream_message(error["message"])
    return scrub_upstream_message(raw.decode("utf-8", "replace")) or "upstream error"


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
) -> None:
    cost = compute_cost_micros(usage, price) if usage is not None and price is not None else 0
    if usage is not None and price is None:
        log_event("pricing_missing", alias=alias, provider=row.provider if row else None)

    get_ledger(get_settings()).record(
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


async def resolve_target(
    session: AsyncSession, principal: Principal, model: str
) -> tuple[repos.ModelAliasRow, list[repos.DeploymentRow], Price | None]:
    try:
        alias = await repos.resolve_org_alias(session, principal.org_id, model)
    except repos.AliasNotFound as exc:
        raise GatewayError(ErrorCode.model_not_found, f"model {model!r} not found") from exc

    if not await repos.team_can_access(session, principal.team_id, alias.id):
        raise GatewayError(ErrorCode.model_not_allowed, f"team is not allowed to use {model!r}")

    try:
        deployments = await repos.load_deployments(session, alias.id, principal.org_id)
    except repos.NoDeployment as exc:
        raise GatewayError(ErrorCode.no_healthy_deployment, f"no healthy deployment for {model!r}") from exc

    first = deployments[0]
    price = await repos.resolve_price(session, first.provider, first.upstream_model)
    return alias, deployments, price


async def call_upstream(
    request: Request,
    settings: Settings,
    row: repos.DeploymentRow,
    chat_request: ChatRequest,
) -> tuple[UpstreamResponse, int]:
    adapter = get_adapter(row.provider)
    secret = decrypt(settings, row.secret_cipher) if row.secret_cipher else ""
    call = adapter.prepare(
        base_url=row.base_url, secret=secret, upstream_model=row.upstream_model, request=chat_request
    )
    transport = Transport(request.app.state.http)
    timeouts = timeouts_for(row.timeouts, settings)

    last_error: Exception | None = None
    for attempt in range(settings.max_upstream_attempts):
        try:
            response = await transport.send(call, timeouts=timeouts)
        except (UpstreamTimeout, UpstreamUnavailable) as exc:
            last_error = exc
            if attempt + 1 >= settings.max_upstream_attempts:
                raise GatewayError(
                    ErrorCode.upstream_timeout if isinstance(exc, UpstreamTimeout) else ErrorCode.upstream_error,
                    scrub_upstream_message(str(exc)) or "upstream call failed",
                ) from exc
            continue

        if 200 <= response.status < 300:
            return response, attempt + 1

        retry_after = parse_retry_after(response.headers.get("retry-after"))
        if should_retry_status(
            response.status,
            attempt=attempt,
            max_attempts=settings.max_upstream_attempts,
            retry_after_s=retry_after,
        ):
            if retry_after:
                await asyncio.sleep(min(retry_after, 2.0))
            continue

        raise GatewayError(map_upstream(row.provider, response.status), message_from_payload(response.body))

    raise GatewayError(ErrorCode.upstream_error, scrub_upstream_message(str(last_error)) or "upstream failed")


@router.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    settings = get_settings()
    started = time.perf_counter()
    request_id: UUID = getattr(request.state, "request_id", None) or uuid4()
    sessionmaker = get_sessionmaker(settings)

    async with sessionmaker() as session:
        principal = await authenticate(request, settings, session)
        body = parse_body(await read_json(request, settings))
        chat_request = to_chat_request(body)

        try:
            alias, deployments, price = await resolve_target(session, principal, body.model)
        except GatewayError as exc:
            record(
                request_id,
                principal,
                status="rejected",
                alias=body.model,
                http_status=exc.http_status,
                error_code=exc.code,
                started=started,
            )
            raise

    candidates = [Candidate(row.deployment_id, row.priority, row.weight) for row in deployments]
    by_id = {row.deployment_id: row for row in deployments}
    try:
        chosen = pick(candidates, _rng)
    except NoCandidate as exc:
        error = GatewayError(ErrorCode.no_healthy_deployment, "no deployment available")
        record(
            request_id,
            principal,
            status="rejected",
            alias=body.model,
            http_status=error.http_status,
            error_code=error.code,
            started=started,
        )
        raise error from exc

    row = by_id[chosen.deployment_id]

    try:
        get_adapter(row.provider)
    except UnknownProvider as exc:
        error = GatewayError(ErrorCode.internal_error, f"provider {row.provider!r} is not registered")
        record(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            row=row,
            http_status=500,
            error_code=error.code,
            started=started,
        )
        raise error from exc

    if body.stream:
        return await stream_response(
            request, settings, request_id, principal, body, chat_request, alias, row, price, started
        )

    return await complete_response(
        request, settings, request_id, principal, body, chat_request, alias, row, price, started
    )


async def complete_response(
    request: Request,
    settings: Settings,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    chat_request: ChatRequest,
    alias: repos.ModelAliasRow,
    row: repos.DeploymentRow,
    price: Price | None,
    started: float,
) -> Response:
    try:
        response, attempts = await call_upstream(request, settings, row, chat_request)
    except GatewayError as exc:
        record(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            row=row,
            attempts=0,
            http_status=exc.http_status,
            error_code=exc.code,
            started=started,
        )
        raise

    adapter = get_adapter(row.provider)
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError as exc:
        error = GatewayError(ErrorCode.upstream_error, "upstream returned invalid JSON")
        record(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            row=row,
            attempts=attempts,
            http_status=502,
            error_code=error.code,
            started=started,
        )
        raise error from exc

    usage = usage_of(adapter, payload, chat_request)
    record(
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
    )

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


def usage_of(adapter: ProviderAdapter, payload: Any, chat_request: ChatRequest) -> Usage:
    raw = payload.get("usage") if isinstance(payload, dict) else None
    if isinstance(raw, dict):
        return adapter.normalize_usage(raw)
    return estimated_usage(chat_request, extracted_text(payload))


def extracted_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


def estimated_usage(chat_request: ChatRequest, text: str) -> Usage:
    return Usage(
        input_tokens=estimate_messages_tokens(list(chat_request.messages)),
        output_tokens=estimate_tokens(text),
        source="estimated",
    )


async def stream_response(
    request: Request,
    settings: Settings,
    request_id: UUID,
    principal: Principal,
    body: ChatCompletionBody,
    chat_request: ChatRequest,
    alias: repos.ModelAliasRow,
    row: repos.DeploymentRow,
    price: Price | None,
    started: float,
) -> Response:
    adapter = get_adapter(row.provider)
    secret = decrypt(settings, row.secret_cipher) if row.secret_cipher else ""
    call = adapter.prepare(
        base_url=row.base_url, secret=secret, upstream_model=row.upstream_model, request=chat_request
    )
    transport = Transport(request.app.state.http)
    timeouts = timeouts_for(row.timeouts, settings)

    try:
        upstream = await transport.open_stream(call, timeouts=timeouts)
    except UpstreamTimeout as exc:
        error = GatewayError(ErrorCode.upstream_timeout, scrub_upstream_message(str(exc)) or "upstream timeout")
        record(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            row=row,
            stream=True,
            http_status=504,
            error_code=error.code,
            started=started,
        )
        raise error from exc
    except UpstreamUnavailable as exc:
        error = GatewayError(ErrorCode.upstream_error, scrub_upstream_message(str(exc)) or "upstream unavailable")
        record(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            row=row,
            stream=True,
            http_status=502,
            error_code=error.code,
            started=started,
        )
        raise error from exc

    if upstream.status != 200:
        error = GatewayError(map_upstream(row.provider, upstream.status), message_from_payload(upstream.body))
        record(
            request_id,
            principal,
            status="failed",
            alias=body.model,
            row=row,
            stream=True,
            http_status=error.http_status,
            error_code=error.code,
            started=started,
        )
        raise error

    state = StreamState()

    async def generate() -> Any:
        try:
            async for chunk in relay(upstream.chunks, request, started, state):
                yield chunk
        finally:
            try:
                await upstream.close()
            except Exception as exc:
                log_event("stream.close_failed", error=str(exc)[:200])
            usage = (
                adapter.normalize_usage(state.usage)
                if state.usage is not None
                else estimated_usage(chat_request, state.text)
            )
            status = "cancelled" if state.aborted else "success"
            record(
                request_id,
                principal,
                status=status,
                alias=body.model,
                row=row,
                stream=True,
                attempts=1,
                http_status=200,
                usage=usage,
                price=price,
                incomplete=state.aborted or not state.finished,
                ttft_ms=state.ttft_ms,
                started=started,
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

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
    )
