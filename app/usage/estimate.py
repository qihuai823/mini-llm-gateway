from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import ceil


def estimate_tokens(text: str) -> int:
    """Fallback counter for when the upstream omits usage. Always ledgered as estimated."""
    if not text:
        return 0
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    wide_chars = len(text) - ascii_chars
    return max(1, ceil(ascii_chars / 4) + ceil(wide_chars / 1.5))


def estimate_messages_tokens(messages: Sequence[Mapping[str, object]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            total += sum(estimate_tokens(part.get("text", "")) for part in content if isinstance(part, dict))
        total += 4
    return max(1, total)
