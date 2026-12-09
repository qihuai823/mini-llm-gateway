from __future__ import annotations

from dataclasses import dataclass

from app.providers.base import Usage

TOKENS_PER_PRICE_UNIT = 1_000_000


@dataclass(frozen=True, slots=True)
class Price:
    version_id: int
    currency: str
    input_micros_per_1m: int
    cached_micros_per_1m: int
    output_micros_per_1m: int
    reasoning_micros_per_1m: int | None


@dataclass(frozen=True, slots=True)
class Billable:
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    reasoning_tokens: int


def billable_split(usage: Usage) -> Billable:
    """cached is a subset of input and reasoning a subset of output, so subtract before pricing."""
    cached = min(max(usage.cached_tokens, 0), max(usage.input_tokens, 0))
    reasoning = min(max(usage.reasoning_tokens, 0), max(usage.output_tokens, 0))
    return Billable(
        input_tokens=max(usage.input_tokens - cached, 0),
        cached_tokens=cached,
        output_tokens=max(usage.output_tokens - reasoning, 0),
        reasoning_tokens=reasoning,
    )


def compute_cost_micros(usage: Usage, price: Price) -> int:
    parts = billable_split(usage)
    reasoning_unit_price = price.reasoning_micros_per_1m
    if reasoning_unit_price is None:
        reasoning_unit_price = price.output_micros_per_1m

    numerator = (
        parts.input_tokens * price.input_micros_per_1m
        + parts.cached_tokens * price.cached_micros_per_1m
        + parts.output_tokens * price.output_micros_per_1m
        + parts.reasoning_tokens * reasoning_unit_price
    )
    if numerator <= 0:
        return 0
    return -(-numerator // TOKENS_PER_PRICE_UNIT)


def estimate_reserve_micros(usage: Usage, price: Price, max_tokens: int) -> int:
    """Upper bound used for budget reservation: expects the full output budget to be spent."""
    worst_case = Usage(
        input_tokens=usage.input_tokens,
        cached_tokens=0,
        output_tokens=max(max_tokens, 0),
        reasoning_tokens=0,
        source="estimated",
    )
    return compute_cost_micros(worst_case, price)
