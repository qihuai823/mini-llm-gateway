from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import Settings
from app.errors import ErrorCode, GatewayError
from app.observability import log_event
from app.providers.base import ChatRequest

# Matches the largest context window any supported vendor accepts. Without a ceiling a caller can
# ask for 1e8 tokens, which makes every reservation estimate meaningless.
MAX_OUTPUT_TOKENS = 200_000


class Message(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[dict[str, Any]] | None = None


class ChatCompletionBody(BaseModel):
    # `ignore` keeps us tolerant of vendor-specific extras, but every dropped key is now logged so
    # a silently changed model behaviour cannot go unnoticed (gap G4).
    model_config = ConfigDict(extra="ignore")

    model: str
    messages: list[Message] = Field(min_length=1)
    stream: bool = False
    # Upper bound matches the largest context any supported vendor accepts; without it a caller can
    # ask for 1e8 tokens, which makes reservation estimates meaningless.
    max_tokens: int | None = Field(default=None, ge=1, le=MAX_OUTPUT_TOKENS)
    temperature: float | None = None
    top_p: float | None = None
    stop: str | list[str] | None = None
    user: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    n: int | None = Field(default=None, ge=1, le=128)
    seed: int | None = None
    response_format: dict[str, Any] | None = None
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    logprobs: bool | None = None
    top_logprobs: int | None = Field(default=None, ge=0, le=20)
    parallel_tool_calls: bool | None = None
    stream_options: dict[str, Any] | None = None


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


def known_field_names() -> frozenset[str]:
    return frozenset(ChatCompletionBody.model_fields)


def parse_body(payload: dict[str, Any]) -> ChatCompletionBody:
    dropped = sorted(set(payload) - known_field_names())
    if dropped:
        # Not an error: OpenAI clients send plenty of extras. But it must be observable, because a
        # dropped `response_format` or `seed` silently changes what the model does.
        log_event("request.fields_dropped", fields=dropped)
    try:
        return ChatCompletionBody.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"])
        raise GatewayError(ErrorCode.invalid_request, f"{location}: {first['msg']}") from exc


def to_chat_request(body: ChatCompletionBody, idempotency_key: str | None = None) -> ChatRequest:
    stop: tuple[str, ...] | None = None
    if isinstance(body.stop, str):
        stop = (body.stop,)
    elif isinstance(body.stop, list):
        stop = tuple(body.stop)
    return ChatRequest(
        alias=body.model,
        messages=tuple(message.model_dump(exclude_none=True) for message in body.messages),
        stream=body.stream,
        idempotency_key=idempotency_key,
        max_tokens=body.max_tokens,
        temperature=body.temperature,
        top_p=body.top_p,
        stop=stop,
        tools=tuple(body.tools) if body.tools else None,
        tool_choice=body.tool_choice,
        n=body.n,
        seed=body.seed,
        response_format=body.response_format,
        presence_penalty=body.presence_penalty,
        frequency_penalty=body.frequency_penalty,
        logprobs=body.logprobs,
        top_logprobs=body.top_logprobs,
        parallel_tool_calls=body.parallel_tool_calls,
        user=body.user,
        stream_options=body.stream_options,
    )
