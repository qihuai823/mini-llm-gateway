"""The third vendor forced the shared adapter out of the two copies that preceded it."""

from __future__ import annotations

import pytest

from app.providers.openai_compat import OpenAICompatibleAdapter
from app.providers.qwen import QwenAdapter
from app.providers.registry import get_adapter, registered


def test_qwen_is_registered() -> None:
    assert "qwen" in registered()
    assert get_adapter("qwen").name == "qwen"


def test_qwen_usage_matches_the_nested_dashscope_shape() -> None:
    # Captured from a live call; see docs/fixtures/qwen/v2_nonstream.json.
    raw = {
        "prompt_tokens": 68,
        "completion_tokens": 32,
        "total_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 12, "text_tokens": 56},
        "completion_tokens_details": {"reasoning_tokens": 28, "text_tokens": 4},
    }

    usage = QwenAdapter().normalize_usage(raw)

    assert usage.input_tokens == 68
    assert usage.cached_tokens == 12
    assert usage.output_tokens == 32
    assert usage.reasoning_tokens == 28


def test_subset_fields_are_clamped_at_the_parent() -> None:
    """A vendor reporting cached > input must not produce negative billable input."""
    raw = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 999},
        "completion_tokens_details": {"reasoning_tokens": 999},
    }

    usage = QwenAdapter().normalize_usage(raw)

    assert usage.cached_tokens == 10
    assert usage.reasoning_tokens == 5


def test_both_vendors_share_one_request_builder() -> None:
    from app.providers.deepseek import DeepSeekAdapter

    common = (OpenAICompatibleAdapter,)
    assert issubclass(DeepSeekAdapter, common)
    assert issubclass(QwenAdapter, common)


@pytest.mark.parametrize("provider", ["deepseek", "qwen"])
def test_credentialed_vendors_send_the_bearer_header(provider: str) -> None:
    from app.providers.base import ChatRequest

    call = get_adapter(provider).prepare(
        base_url="https://example.invalid/v1",
        secret="x-test-token",  # noqa: S106  # fixture value, not a credential
        upstream_model="m",
        request=ChatRequest(alias="a", messages=({"role": "user", "content": "hi"},)),
    )
    assert call.headers["Authorization"] == "Bearer x-test-token"
