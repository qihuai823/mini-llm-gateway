from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.providers.base import ChatRequest, UpstreamCall, Usage


class DeepSeekAdapter:
    name = "deepseek"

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
            body["stream_options"] = {"include_usage": True}
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.stop is not None:
            body["stop"] = list(request.stop)

        return UpstreamCall(
            provider=self.name,
            url=f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            json_body=body,
        )

    def normalize_usage(self, raw: Mapping[str, Any]) -> Usage:
        input_tokens = _as_int(raw.get("prompt_tokens"))
        cached_tokens = min(_as_int(raw.get("prompt_cache_hit_tokens")), input_tokens)
        output_tokens = _as_int(raw.get("completion_tokens"))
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
