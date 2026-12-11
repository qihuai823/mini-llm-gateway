from __future__ import annotations

from app.providers.openai_compat import OpenAICompatibleAdapter


# Verified against the live API: docs/QWEN_VERIFIED.md and docs/fixtures/qwen/.
#
# Differences from DeepSeek that the shared adapter already absorbs:
#   - cached tokens are nested under prompt_tokens_details.cached_tokens
#   - reasoning tokens are nested under completion_tokens_details.reasoning_tokens
#
# Difference it does not absorb: an unknown model returns HTTP 404, while DeepSeek returns 400.
# Any error mapping keyed on status alone must not assume one vendor's shape.
class QwenAdapter(OpenAICompatibleAdapter):
    name = "qwen"
