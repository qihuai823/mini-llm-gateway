from __future__ import annotations

from app.providers.openai_compat import OpenAICompatibleAdapter


class OllamaAdapter(OpenAICompatibleAdapter):
    """Local Ollama via its OpenAI-compatible /v1 surface.

    Two differences from a hosted vendor:

    - No credential. `base_url` points at the user's own machine, so the Authorization header is
      omitted entirely rather than sent empty.
    - No cache or reasoning accounting. Ollama reports prompt_tokens / completion_tokens only, so
      the two subset fields stay at zero rather than being invented. `scripts/probe_ollama.py`
    re-checks this against a live server; record the result in docs/OLLAMA_VERIFIED.md.
    """

    name = "ollama"
