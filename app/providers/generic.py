"""Catch-all adapter for any vendor that speaks the OpenAI chat-completions protocol.

LiteLLM's value is that you can paste a new vendor's key into a config file and it works, without
a code change. The same is possible here because the wire format is shared: a provider name that
has no dedicated adapter is served by this class, with the base URL and secret coming from the
credential row.

A dedicated adapter is still required when the vendor differs beyond the wire format — different
auth headers (Azure's api-key), a different protocol (Anthropic messages), or usage/error shapes
that need their own mapping.
"""

from __future__ import annotations

from app.providers.openai_compat import OpenAICompatibleAdapter


class GenericOpenAICompatibleAdapter(OpenAICompatibleAdapter):
    """Named at construction so ledger rows and logs still record the vendor, not "generic"."""

    def __init__(self, name: str) -> None:
        self.name = name
