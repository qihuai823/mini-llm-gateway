from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from app.providers.base import ChatRequest, MockBehavior, UpstreamCall, Usage

DEFAULT_BODY: dict[str, Any] = {
    "id": "chatcmpl-mock",
    "object": "chat.completion",
    "created": 0,
    "model": "mock",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "mock reply"},
            "finish_reason": "stop",
        }
    ],
    "usage": {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "prompt_cache_hit_tokens": 4,
        "completion_tokens_details": {"reasoning_tokens": 0},
    },
}

BEHAVIORS: dict[str, MockBehavior] = {
    "ok": MockBehavior(),
    "slow": MockBehavior(delay_ms=1500),
    "rate-limit": MockBehavior(status=429),
    "server-error": MockBehavior(status=500),
    "empty": MockBehavior(empty_body=True),
    "bad-json": MockBehavior(invalid_json=True),
    "no-usage": MockBehavior(drop_usage=True),
}


class MockAdapter:
    """Fault-injecting upstream. The behavior is carried by the deployment's upstream_model."""

    name = "mock"

    def prepare(
        self,
        *,
        base_url: str,
        secret: str,
        upstream_model: str,
        request: ChatRequest,
    ) -> UpstreamCall:
        behavior = BEHAVIORS.get(upstream_model, MockBehavior())
        return UpstreamCall(
            provider=self.name,
            url="mock://upstream",
            headers={},
            json_body={"model": upstream_model},
            mock=behavior,
        )

    def normalize_usage(self, raw: Mapping[str, Any]) -> Usage:
        input_tokens = int(raw.get("prompt_tokens") or 0)
        cached = min(int(raw.get("prompt_cache_hit_tokens") or 0), input_tokens)
        output = int(raw.get("completion_tokens") or 0)
        details = raw.get("completion_tokens_details")
        reasoning = 0
        if isinstance(details, Mapping):
            reasoning = min(int(details.get("reasoning_tokens") or 0), output)
        return Usage(
            input_tokens=input_tokens,
            cached_tokens=cached,
            output_tokens=output,
            reasoning_tokens=reasoning,
            source="upstream",
        )


STREAM_WORDS: tuple[str, ...] = ("mock ", "reply ", "streamed ", "in ", "pieces")


def _frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"


def stream_frames(delay_ms: int = 0, *, include_usage: bool = True) -> list[str]:
    frames = [
        _frame(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": word}}],
            }
        )
        for word in STREAM_WORDS
    ]
    frames.append(
        _frame(
            {"id": "chatcmpl-mock", "model": "mock", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        )
    )
    if include_usage:
        frames.append(_frame({"id": "chatcmpl-mock", "model": "mock", "choices": [], "usage": DEFAULT_BODY["usage"]}))
    frames.append("data: [DONE]\n\n")
    return frames
