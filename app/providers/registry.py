from __future__ import annotations

from app.providers.base import ProviderAdapter
from app.providers.deepseek import DeepSeekAdapter
from app.providers.mock import MockAdapter
from app.providers.ollama import OllamaAdapter
from app.providers.qwen import QwenAdapter

_ADAPTERS: dict[str, ProviderAdapter] = {
    provider.name: provider for provider in (DeepSeekAdapter(), QwenAdapter(), OllamaAdapter(), MockAdapter())
}


class UnknownProvider(Exception):
    pass


def get_adapter(provider: str) -> ProviderAdapter:
    adapter = _ADAPTERS.get(provider)
    if adapter is None:
        raise UnknownProvider(provider)
    return adapter


def registered() -> tuple[str, ...]:
    return tuple(_ADAPTERS)
