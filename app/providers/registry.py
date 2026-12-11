from __future__ import annotations

from app.observability import log_event
from app.providers.base import ProviderAdapter
from app.providers.deepseek import DeepSeekAdapter
from app.providers.generic import GenericOpenAICompatibleAdapter
from app.providers.mock import MockAdapter
from app.providers.ollama import OllamaAdapter
from app.providers.qwen import QwenAdapter

_ADAPTERS: dict[str, ProviderAdapter] = {
    provider.name: provider for provider in (DeepSeekAdapter(), QwenAdapter(), OllamaAdapter(), MockAdapter())
}


class UnknownProvider(Exception):
    pass


def get_adapter(provider: str) -> ProviderAdapter:
    """Named adapters first, then a generic OpenAI-compatible one.

    Falling back instead of failing is what makes "add a vendor key" a config change: any provider
    whose wire format is OpenAI-compatible works without touching this file. Vendor-specific
    behaviour the base class cannot express belongs in a dedicated adapter, listed above.
    """
    adapter = _ADAPTERS.get(provider)
    if adapter is not None:
        return adapter

    if not provider.strip() or provider.startswith("_"):
        raise UnknownProvider(provider)

    log_event("provider.generic_adapter", provider=provider)
    return GenericOpenAICompatibleAdapter(provider)


def registered() -> tuple[str, ...]:
    """Providers with a dedicated adapter. Everyone else is served generically."""
    return tuple(_ADAPTERS)


def has_dedicated_adapter(provider: str) -> bool:
    return provider in _ADAPTERS
