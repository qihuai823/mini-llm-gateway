"""Any OpenAI-compatible vendor should work without a new adapter class.

This is the LiteLLM-shaped promise: adding a key is a config change, not a code change.
"""

from __future__ import annotations

import pytest

from app.providers.base import ChatRequest
from app.providers.generic import GenericOpenAICompatibleAdapter
from app.providers.registry import UnknownProvider, get_adapter, has_dedicated_adapter, registered

REQUEST = ChatRequest(alias="chat-fast", messages=({"role": "user", "content": "hi"},))


def test_an_unknown_provider_falls_back_to_the_generic_adapter() -> None:
    adapter = get_adapter("moonshot")

    assert isinstance(adapter, GenericOpenAICompatibleAdapter)
    assert adapter.name == "moonshot"


def test_the_generic_adapter_builds_a_standard_openai_call() -> None:
    call = get_adapter("moonshot").prepare(
        base_url="https://api.moonshot.cn/v1",
        secret="sk-test",  # noqa: S106  # fixture value, not a credential
        upstream_model="moonshot-v1-8k",
        request=REQUEST,
    )

    assert call.url == "https://api.moonshot.cn/v1/chat/completions"
    assert call.headers["Authorization"] == "Bearer sk-test"
    assert call.json_body["model"] == "moonshot-v1-8k"
    # The ledger needs the real vendor, not the catch-all name.
    assert call.provider == "moonshot"


def test_dedicated_adapters_still_win() -> None:
    assert has_dedicated_adapter("deepseek")
    assert has_dedicated_adapter("qwen")
    assert get_adapter("deepseek").name == "deepseek"
    assert not isinstance(get_adapter("deepseek"), GenericOpenAICompatibleAdapter)


@pytest.mark.parametrize("provider", ["", "   ", "_internal"])
def test_obviously_invalid_names_are_still_rejected(provider: str) -> None:
    with pytest.raises(UnknownProvider):
        get_adapter(provider)


def test_registered_only_lists_adapters_with_code() -> None:
    assert set(registered()) >= {"deepseek", "qwen", "ollama", "mock"}
    assert "moonshot" not in registered()
