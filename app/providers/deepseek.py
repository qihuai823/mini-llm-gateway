from __future__ import annotations

from app.providers.openai_compat import OpenAICompatibleAdapter


# Verified against the live API: docs/DEEPSEEK_VERIFIED.md and docs/fixtures/deepseek/.
# DeepSeek reports prompt_cache_hit_tokens at the top level and reasoning under
# completion_tokens_details; the shared adapter reads both shapes.
#
# One vendor-specific fact worth keeping in mind: an unknown model returns HTTP 400 (not 404), so
# the error mapping table keys on the body's error code rather than the status alone.
class DeepSeekAdapter(OpenAICompatibleAdapter):
    name = "deepseek"
