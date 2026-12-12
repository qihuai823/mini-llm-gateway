"""Admission-time cost bounds.

Two different things live here, and they must never be confused:

* `heuristic_input_tokens` — an estimate. Cheap, usually close, **not a proof**. `admit` mode uses it.
* `byte_input_bound` — a proof under a stated premise: for byte-level BPE encoders a token cannot
  cover less than one byte, so `tokens <= UTF-8 byte length`. `strict` mode requires it.

Nothing here may be described as an upper bound unless it is `provable=True`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# Every refusal names the missing proof so an operator can act on it.
MULTIMODAL = "multimodal_content"
NO_MODEL_CAP = "model_output_cap_undeclared"
NO_REASONING_CAP = "reasoning_cap_undeclared"
NO_PRICE = "price_missing"
RECONCILE_STALE = "reconciliation_stale"
COUNTER_UNAVAILABLE = "counter_unavailable"


class Unprovable(Exception):
    """Raised when a request has no provable cost bound; `strict` turns this into a rejection."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Bound:
    """A token bound plus how it was obtained. `provable=False` is an estimate, not a proof.

    Visible output and reasoning are kept apart because vendors price them differently; collapsing
    them would under-price a reasoning-heavy model.
    """

    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    basis: str
    provable: bool


def _is_multimodal(messages: list[dict[str, Any]]) -> bool:
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") not in (None, "text"):
                return True
    return False


def billable_payload(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> bytes:
    """The exact JSON that carries billed input: every message plus the tool definitions.

    Tool schemas are billed by vendors but were never counted by the previous estimator, so they
    belong in the bound. Serialising with the same compact separators the adapter uses keeps the
    byte count close to what is actually sent.
    """
    payload: dict[str, Any] = {"messages": messages}
    if tools:
        payload["tools"] = tools
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def byte_input_bound(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
    """Provable input bound under a byte-level BPE premise.

    Premise (must be stated wherever this number is used): the vendor tokenizer is a byte-level BPE
    such that a token encodes at least one byte of the original UTF-8 text. Under that premise the
    token count cannot exceed the byte count. It is deliberately conservative: Chinese text is
    roughly 3x over-estimated.
    """
    if _is_multimodal(messages):
        raise Unprovable(MULTIMODAL, "image/audio parts have no reliable token bound")
    return len(billable_payload(messages, tools))


def declared_output_bound(price: Any, requested_max_tokens: int | None, n: int | None) -> tuple[int, int]:
    """Output upper bound from declared model capability, never from `max_tokens` alone.

    `max_tokens` bounds visible completion tokens but not reasoning tokens (measured: max_tokens=1
    produced 228 reasoning tokens), so reasoning must come from its own declaration.
    """
    declared_output = getattr(price, "max_output_tokens", None)
    declared_reasoning = getattr(price, "max_reasoning_tokens", None)

    if declared_output is None:
        raise Unprovable(NO_MODEL_CAP, "model has no declared max_output_tokens")
    if declared_reasoning is None:
        raise Unprovable(NO_REASONING_CAP, "model has no declared max_reasoning_tokens (0 is a declaration)")

    visible = declared_output if requested_max_tokens is None else min(requested_max_tokens, declared_output)
    candidates = max(n or 1, 1)
    return int(visible * candidates), int(declared_reasoning * candidates)


def strict_bound(
    price: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    requested_max_tokens: int | None,
    n: int | None,
) -> Bound:
    """A bound that `strict` mode can act on, or `Unprovable`."""
    if price is None:
        raise Unprovable(NO_PRICE, "no active price row for this model")
    input_tokens = byte_input_bound(messages, tools)
    output_tokens, reasoning_tokens = declared_output_bound(price, requested_max_tokens, n)
    return Bound(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        basis="bytes",
        provable=True,
    )


PREMISE = (
    "Token count is bounded by UTF-8 byte length only for byte-level BPE encoders where a token "
    "encodes at least one byte. Under any other tokenizer this number is conservative but the "
    "guarantee does not hold."
)
