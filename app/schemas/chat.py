from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import Settings
from app.errors import ErrorCode, GatewayError
from app.providers.base import ChatRequest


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
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None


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
        tools=tuple(body.tools) if body.tools else None,
        tool_choice=body.tool_choice,
    )
