"""Shared implementation for vendors that speak the OpenAI chat-completions protocol.

DeepSeek, DashScope (Qwen) and Ollama all expose the same surface, so a third copy of the request
builder would be pure duplication. Vendors differ only in details the subclass overrides.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.providers.base import ChatRequest, UpstreamCall, Usage


class OpenAICompatibleAdapter:
    name: str = "openai-compatible"

    def prepare(
        self,
        *,
        base_url: str,
        secret: str,
        upstream_model: str,
        request: ChatRequest,
    ) -> UpstreamCall:
        body: dict[str, Any] = {
            "model": upstream_model,
            "messages": [dict(message) for message in request.messages],
            "stream": request.stream,
        }
        if request.stream:
            # The gateway needs usage to bill correctly, so include_usage wins over a client value.
            body["stream_options"] = {**(request.stream_options or {}), "include_usage": True}
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.stop is not None:
            body["stop"] = list(request.stop)
        if request.tools is not None:
            body["tools"] = [dict(tool) for tool in request.tools]
        if request.tool_choice is not None:
            body["tool_choice"] = request.tool_choice
        # Everything below used to be dropped silently (gap G4), which changed model behaviour with
        # no error at all. Forward when present; absence means "let the vendor default apply".
        if request.n is not None:
            body["n"] = request.n
        if request.seed is not None:
            body["seed"] = request.seed
        if request.response_format is not None:
            body["response_format"] = dict(request.response_format)
        if request.presence_penalty is not None:
            body["presence_penalty"] = request.presence_penalty
        if request.frequency_penalty is not None:
            body["frequency_penalty"] = request.frequency_penalty
        if request.logprobs is not None:
            body["logprobs"] = request.logprobs
        if request.top_logprobs is not None:
            body["top_logprobs"] = request.top_logprobs
        if request.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = request.parallel_tool_calls
        if request.user is not None:
            body["user"] = request.user

        headers = {"Content-Type": "application/json"}
        # An empty Bearer token is not the same as no credential: omit the header entirely.
        if secret:
            headers["Authorization"] = f"Bearer {secret}"

        return UpstreamCall(
            provider=self.name,
            url=f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json_body=body,
        )

    def normalize_usage(self, raw: Mapping[str, Any]) -> Usage:
        input_tokens = _as_int(raw.get("prompt_tokens"))
        output_tokens = _as_int(raw.get("completion_tokens"))

        # Vendors report the two subsets in different places: DeepSeek has a top-level
        # prompt_cache_hit_tokens, DashScope nests cached tokens under prompt_tokens_details.
        # Both may be present; either is a subset of its parent, so clamp instead of trusting.
        prompt_details = raw.get("prompt_tokens_details")
        cached_from_details = prompt_details.get("cached_tokens") if isinstance(prompt_details, Mapping) else None
        cached_raw = raw.get("prompt_cache_hit_tokens")
        cached_tokens = min(_as_int(cached_raw if cached_raw is not None else cached_from_details), input_tokens)

        details = raw.get("completion_tokens_details")
        reasoning_raw = details.get("reasoning_tokens") if isinstance(details, Mapping) else None
        reasoning_tokens = min(_as_int(reasoning_raw), output_tokens)

        return Usage(
            input_tokens=input_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            source="upstream",
        )


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float):
        return max(int(value), 0)
    return 0
