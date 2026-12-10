from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.providers.base import ChatRequest, UpstreamCall, Usage


class OllamaAdapter:
    """Local Ollama via its OpenAI-compatible /v1 surface.

    Two differences from a hosted vendor:

    - No credential. `base_url` points at the user's own machine, so the Authorization header is
      omitted entirely rather than sent empty.
    - No cache or reasoning accounting. Ollama reports prompt_tokens / completion_tokens only, so
      the two subset fields stay at zero instead of being guessed.
    """

    name = "ollama"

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

        headers = {"Content-Type": "application/json"}
        if secret:
            headers["Authorization"] = f"Bearer {secret}"

        return UpstreamCall(
            provider=self.name,
            url=f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json_body=body,
        )

    def normalize_usage(self, raw: Mapping[str, Any]) -> Usage:
        # Ollama's OpenAI surface reports prompt_tokens and completion_tokens; it has no cache-hit
        # or reasoning counters, so those two subsets stay at zero rather than being invented.
        # `scripts/probe_ollama.py` re-checks this against a live server; record the result in
        # docs/OLLAMA_VERIFIED.md.
        input_tokens = _as_int(raw.get("prompt_tokens"))
        output_tokens = _as_int(raw.get("completion_tokens"))

        return Usage(
            input_tokens=input_tokens,
            cached_tokens=0,
            output_tokens=output_tokens,
            reasoning_tokens=0,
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
