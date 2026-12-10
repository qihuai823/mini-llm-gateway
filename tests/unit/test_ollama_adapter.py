from __future__ import annotations

from app.providers.base import ChatRequest
from app.providers.ollama import OllamaAdapter
from app.providers.registry import registered

ADAPTER = OllamaAdapter()
REQUEST = ChatRequest(alias="chat-local", messages=({"role": "user", "content": "hi"},))


def test_the_adapter_is_registered() -> None:
    assert "ollama" in registered()


def test_url_appends_the_openai_path_to_a_versioned_base() -> None:
    call = ADAPTER.prepare(
        base_url="http://localhost:11434/v1",
        secret="",
        upstream_model="qwen2.5:3b",
        request=REQUEST,
    )
    assert call.url == "http://localhost:11434/v1/chat/completions"


def test_a_trailing_slash_does_not_double_up_the_path() -> None:
    call = ADAPTER.prepare(
        base_url="http://localhost:11434/v1/",
        secret="",
        upstream_model="qwen2.5:3b",
        request=REQUEST,
    )
    assert call.url == "http://localhost:11434/v1/chat/completions"


def test_no_authorization_header_is_sent_without_a_secret() -> None:
    """An empty Bearer token is not the same as no credential; the header is omitted outright."""
    call = ADAPTER.prepare(
        base_url="http://localhost:11434/v1",
        secret="",
        upstream_model="qwen2.5:3b",
        request=REQUEST,
    )
    assert "Authorization" not in call.headers
    assert call.headers["Content-Type"] == "application/json"


def test_a_secret_is_forwarded_when_one_is_configured() -> None:
    call = ADAPTER.prepare(
        base_url="https://ollama.example.com/v1",
        secret="remote-token",  # noqa: S106  # fixture value, not a real credential
        upstream_model="qwen2.5:3b",
        request=REQUEST,
    )
    assert call.headers["Authorization"] == "Bearer remote-token"


def test_streaming_asks_for_usage_in_the_final_frame() -> None:
    call = ADAPTER.prepare(
        base_url="http://localhost:11434/v1",
        secret="",
        upstream_model="qwen2.5:3b",
        request=ChatRequest(alias="chat-local", messages=({"role": "user", "content": "hi"},), stream=True),
    )
    assert call.json_body["stream"] is True
    assert call.json_body["stream_options"] == {"include_usage": True}


def test_non_streaming_body_carries_the_sampling_parameters() -> None:
    call = ADAPTER.prepare(
        base_url="http://localhost:11434/v1",
        secret="",
        upstream_model="qwen2.5:3b",
        request=ChatRequest(
            alias="chat-local",
            messages=({"role": "user", "content": "hi"},),
            max_tokens=64,
            temperature=0.2,
            top_p=0.9,
            stop=("\n\n",),
        ),
    )
    assert call.json_body["max_tokens"] == 64
    assert call.json_body["temperature"] == 0.2
    assert call.json_body["top_p"] == 0.9
    assert call.json_body["stop"] == ["\n\n"]
    assert "stream_options" not in call.json_body


def test_usage_keeps_the_two_token_counts_and_zeroes_the_subsets() -> None:
    usage = ADAPTER.normalize_usage({"prompt_tokens": 17, "completion_tokens": 9, "total_tokens": 26})
    assert (usage.input_tokens, usage.output_tokens) == (17, 9)
    assert (usage.cached_tokens, usage.reasoning_tokens) == (0, 0)
    assert usage.source == "upstream"


def test_usage_tolerates_missing_and_invalid_counts() -> None:
    usage = ADAPTER.normalize_usage({"prompt_tokens": None, "completion_tokens": "12"})
    assert (usage.input_tokens, usage.output_tokens) == (0, 0)
