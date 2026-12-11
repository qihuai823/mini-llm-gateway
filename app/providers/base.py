from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol


@dataclass(frozen=True, slots=True)
class ChatRequest:
    alias: str
    messages: tuple[Mapping[str, Any], ...]
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop: tuple[str, ...] | None = None
    tools: tuple[Mapping[str, Any], ...] | None = None
    tool_choice: str | Mapping[str, Any] | None = None
    # Forwarded upstream as `Idempotency-Key` when the caller supplies one, so a retried request
    # that the vendor already processed is not billed twice.
    idempotency_key: str | None = None
    # Fields a client may legitimately send. Every one of them used to be dropped silently, which
    # changed model behaviour without any error; see docs/STREAM_AUDIT.md gap G4.
    n: int | None = None
    seed: int | None = None
    response_format: Mapping[str, Any] | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    logprobs: bool | None = None
    top_logprobs: int | None = None
    parallel_tool_calls: bool | None = None
    user: str | None = None
    stream_options: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Usage:
    """Normalized token counts. cached is a subset of input, reasoning a subset of output."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    source: Literal["upstream", "estimated"] = "upstream"
    cache_subset_of_input: bool = True
    reasoning_subset_of_output: bool = True

    def semantics(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "cache_subset_of_input": self.cache_subset_of_input,
            "reasoning_subset_of_output": self.reasoning_subset_of_output,
        }


@dataclass(frozen=True, slots=True)
class MockBehavior:
    status: int = 200
    delay_ms: int = 0
    empty_body: bool = False
    invalid_json: bool = False
    drop_usage: bool = False


@dataclass(frozen=True, slots=True)
class UpstreamCall:
    provider: str
    url: str
    headers: Mapping[str, str]
    json_body: Mapping[str, Any]
    mock: MockBehavior | None = None


@dataclass(frozen=True, slots=True)
class Timeouts:
    connect_s: float
    ttfb_s: float
    idle_s: float
    total_s: float


class ProviderAdapter(Protocol):
    name: str

    def prepare(
        self,
        *,
        base_url: str,
        secret: str,
        upstream_model: str,
        request: ChatRequest,
    ) -> UpstreamCall: ...

    def normalize_usage(self, raw: Mapping[str, Any]) -> Usage: ...


class UpstreamTimeout(Exception):
    pass


class UpstreamUnavailable(Exception):
    pass
