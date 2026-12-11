"""Gap G4: request fields that used to be dropped silently must reach the upstream body."""

from __future__ import annotations

from typing import Any

from app.providers.base import ChatRequest
from app.providers.openai_compat import OpenAICompatibleAdapter
from app.schemas.chat import parse_body, to_chat_request

ADAPTER = OpenAICompatibleAdapter()


def body_of(**overrides: Any) -> dict[str, Any]:
    request = ChatRequest(alias="chat-qwen", messages=({"role": "user", "content": "hi"},), **overrides)
    call = ADAPTER.prepare(
        base_url="https://example.invalid/v1",
        secret="x-test-token",  # noqa: S106  # fixture value, never sent
        upstream_model="qwen3.8-flash",
        request=request,
    )
    return dict(call.json_body)


def test_fields_that_were_dropped_are_now_forwarded() -> None:
    body = body_of(
        n=2,
        seed=42,
        response_format={"type": "json_object"},
        presence_penalty=-0.5,
        frequency_penalty=0.25,
        logprobs=True,
        top_logprobs=3,
        parallel_tool_calls=False,
        user="u-1",
    )

    assert body["n"] == 2
    assert body["seed"] == 42
    assert body["response_format"] == {"type": "json_object"}
    assert body["presence_penalty"] == -0.5
    assert body["frequency_penalty"] == 0.25
    assert body["logprobs"] is True
    assert body["top_logprobs"] == 3
    assert body["parallel_tool_calls"] is False
    assert body["user"] == "u-1"


def test_absent_fields_are_not_forwarded() -> None:
    body = body_of()

    for key in ("n", "seed", "response_format", "presence_penalty", "logprobs", "user"):
        assert key not in body


def test_client_stream_options_are_merged_but_include_usage_wins() -> None:
    body = body_of(stream=True, stream_options={"include_usage": False, "foo": "bar"})

    assert body["stream_options"]["include_usage"] is True
    assert body["stream_options"]["foo"] == "bar"


def test_schema_accepts_the_full_field_set() -> None:
    parsed = parse_body(
        {
            "model": "chat-qwen",
            "messages": [{"role": "user", "content": "hi"}],
            "n": 2,
            "seed": 7,
            "response_format": {"type": "text"},
            "presence_penalty": 0.0,
            "frequency_penalty": 0.0,
            "logprobs": False,
            "top_logprobs": 0,
            "parallel_tool_calls": True,
            "user": "abc",
        }
    )
    request = to_chat_request(parsed)

    assert request.n == 2
    assert request.seed == 7
    assert request.user == "abc"
    assert request.parallel_tool_calls is True


def test_unknown_fields_are_still_tolerated() -> None:
    """Tolerance is kept; the point of the fix is that dropping is now observable, not fatal."""
    parsed = parse_body(
        {"model": "chat-qwen", "messages": [{"role": "user", "content": "hi"}], "service_tier": "auto"}
    )
    assert parsed.model == "chat-qwen"
