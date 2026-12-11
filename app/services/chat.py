from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.virtual_key import Principal
from app.config import Settings
from app.crypto import decrypt
from app.errors import (
    ErrorCode,
    GatewayError,
    map_upstream,
    parse_retry_after,
    scrub_upstream_message,
    should_retry_status,
)
from app.providers.base import (
    ChatRequest,
    ProviderAdapter,
    Timeouts,
    UpstreamCall,
    UpstreamTimeout,
    UpstreamUnavailable,
    Usage,
)
from app.providers.registry import get_adapter
from app.providers.transport import Transport, UpstreamResponse
from app.store import repos
from app.store.db import get_sessionmaker
from app.usage.estimate import estimate_messages_tokens, estimate_tokens
from app.usage.pricing import Price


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


def timeouts_for(raw: object, settings: Settings) -> Timeouts:
    """A malformed `deployments.timeouts` row must not take the whole endpoint down."""
    values: dict[str, object] = raw if isinstance(raw, dict) else {}
    return Timeouts(
        connect_s=_seconds(values, "connect_ms", settings.connect_timeout_ms),
        ttfb_s=_seconds(values, "ttfb_ms", settings.ttfb_timeout_ms),
        idle_s=_seconds(values, "idle_ms", settings.idle_timeout_ms),
        total_s=_seconds(values, "total_ms", settings.total_timeout_ms),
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


def build_call(settings: Settings, row: repos.DeploymentRow, chat_request: ChatRequest) -> UpstreamCall:
    adapter = get_adapter(row.provider)
    secret = decrypt(settings, row.secret_cipher) if row.secret_cipher else ""
    return adapter.prepare(
        base_url=row.base_url,
        secret=secret,
        upstream_model=row.upstream_model,
        request=chat_request,
    )


async def call_upstream(
    request: Request,
    settings: Settings,
    row: repos.DeploymentRow,
    chat_request: ChatRequest,
    *,
    max_attempts: int | None = None,
) -> tuple[UpstreamResponse, int]:
    call = build_call(settings, row, chat_request)
    transport = Transport(request.app.state.http)
    timeouts = timeouts_for(row.timeouts, settings)
    budget_of_attempts = max_attempts or settings.max_upstream_attempts
    attempts = 0

    for attempt in range(budget_of_attempts):
        attempts = attempt + 1
        try:
            response = await transport.send(call, timeouts=timeouts)
        except UpstreamTimeout as exc:
            if attempts >= budget_of_attempts:
                raise GatewayError(
                    ErrorCode.upstream_timeout,
                    scrub_upstream_message(str(exc)) or "upstream timeout",
                ) from exc
            continue
        except UpstreamUnavailable as exc:
            if attempts >= budget_of_attempts:
                raise GatewayError(
                    ErrorCode.upstream_error,
                    scrub_upstream_message(str(exc)) or "upstream call failed",
                ) from exc
            continue

        if 200 <= response.status < 300:
            return response, attempts

        retry_after = parse_retry_after(response.headers.get("retry-after"))
        if should_retry_status(
            response.status,
            attempt=attempt,
            max_attempts=budget_of_attempts,
            retry_after_s=retry_after,
            retry_server_errors=settings.retry_upstream_status,
        ):
            if retry_after:
                await asyncio.sleep(min(retry_after, 2.0))
            continue

        error = GatewayError(map_upstream(row.provider, response.status), message_from_payload(response.body))
        error.attempts = attempts
        raise error

    raise GatewayError(ErrorCode.upstream_error, "upstream call failed")


def usage_of(adapter: ProviderAdapter, payload: Any, fallback: Usage) -> Usage:
    raw = payload.get("usage") if isinstance(payload, dict) else None
    if isinstance(raw, dict):
        return adapter.normalize_usage(raw)
    return fallback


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


async def price_for(settings: Settings, provider: str, upstream_model: str) -> Price | None:
    """Read the active price per request.

    A cache here once returned a version id whose row had been deleted, so the ledger insert failed
    its foreign key and the row was dropped. Correctness of the ledger beats one indexed read.
    """
    async with get_sessionmaker(settings)() as session:
        return await repos.resolve_price(session, provider, upstream_model)
