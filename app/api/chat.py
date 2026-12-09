from __future__ import annotations

import asyncio
import json
import random
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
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
from app.providers.base import ChatRequest, Timeouts, UpstreamTimeout, UpstreamUnavailable
from app.providers.registry import UnknownProvider, get_adapter
from app.providers.transport import Transport, UpstreamResponse
from app.routing.selector import Candidate, NoCandidate, pick
from app.store import repos
from app.store.db import get_sessionmaker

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
        connect_s=float(raw.get("connect_ms", settings.connect_timeout_ms)) / 1000,
        ttfb_s=float(raw.get("ttfb_ms", settings.ttfb_timeout_ms)) / 1000,
        idle_s=float(raw.get("idle_ms", settings.idle_timeout_ms)) / 1000,
        total_s=float(raw.get("total_ms", settings.total_timeout_ms)) / 1000,
    )


def upstream_message(response: UpstreamResponse) -> str:
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError:
        return scrub_upstream_message(response.body.decode("utf-8", "replace")) or "upstream error"
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return scrub_upstream_message(error["message"])
    return scrub_upstream_message(response.body.decode("utf-8", "replace")) or "upstream error"


async def call_upstream(
    request: Request,
    settings: Settings,
    row: repos.DeploymentRow,
    adapter_provider: str,
    chat_request: ChatRequest,
) -> tuple[UpstreamResponse, int]:
    adapter = get_adapter(adapter_provider)
    secret = decrypt(settings, row.secret_cipher) if row.secret_cipher else ""
    call = adapter.prepare(
        base_url=row.base_url,
        secret=secret,
        upstream_model=row.upstream_model,
        request=chat_request,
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

        raise GatewayError(
            map_upstream(row.provider, response.status),
            upstream_message(response),
        )

    raise GatewayError(ErrorCode.upstream_error, scrub_upstream_message(str(last_error)) or "upstream failed")


@router.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    settings = get_settings()
    sessionmaker = get_sessionmaker(settings)

    async with sessionmaker() as session:
        principal = await authenticate(request, settings, session)
        body = parse_body(await read_json(request, settings))
        chat_request = to_chat_request(body)

        if body.stream:
            raise GatewayError(ErrorCode.invalid_request, "stream=true is not enabled yet, use stream=false")

        try:
            alias = await repos.resolve_org_alias(session, principal.org_id, body.model)
        except repos.AliasNotFound as exc:
            raise GatewayError(ErrorCode.model_not_found, f"model {body.model!r} not found") from exc

        if not await repos.team_can_access(session, principal.team_id, alias.id):
            raise GatewayError(ErrorCode.model_not_allowed, f"team is not allowed to use {body.model!r}")

        try:
            deployments = await repos.load_deployments(session, alias.id, principal.org_id)
        except repos.NoDeployment as exc:
            raise GatewayError(ErrorCode.no_healthy_deployment, f"no healthy deployment for {body.model!r}") from exc

        by_id = {row.deployment_id: row for row in deployments}
        candidates = [Candidate(row.deployment_id, row.priority, row.weight) for row in deployments]
        try:
            chosen = pick(candidates, _rng)
        except NoCandidate as exc:
            raise GatewayError(ErrorCode.no_healthy_deployment, "no deployment available") from exc

    row = by_id[chosen.deployment_id]
    try:
        get_adapter(row.provider)
    except UnknownProvider as exc:
        raise GatewayError(ErrorCode.internal_error, f"provider {row.provider!r} is not registered") from exc

    response, attempts = await call_upstream(request, settings, row, row.provider, chat_request)
    adapter = get_adapter(row.provider)

    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError as exc:
        raise GatewayError(ErrorCode.upstream_error, "upstream returned invalid JSON") from exc

    usage_raw = payload.get("usage") if isinstance(payload, dict) else None
    usage = adapter.normalize_usage(usage_raw) if isinstance(usage_raw, dict) else None

    log_event(
        "chat.completed",
        team_id=principal.team_id,
        alias=body.model,
        deployment_id=row.deployment_id,
        provider=row.provider,
        attempts=attempts,
        input_tokens=usage.input_tokens if usage else 0,
        output_tokens=usage.output_tokens if usage else 0,
    )

    return JSONResponse(content=payload)
