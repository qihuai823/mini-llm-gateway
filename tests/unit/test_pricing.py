from __future__ import annotations

import pytest

from app.providers.base import Usage
from app.usage.pricing import (
    TOKENS_PER_PRICE_UNIT,
    Price,
    billable_split,
    compute_cost_micros,
    estimate_reserve_micros,
)

CHAT_PRICE = Price(
    version_id=1,
    currency="CNY",
    input_micros_per_1m=2_000_000,
    cached_micros_per_1m=500_000,
    output_micros_per_1m=3_000_000,
    reasoning_micros_per_1m=None,
)

REASONING_PRICE = Price(
    version_id=2,
    currency="CNY",
    input_micros_per_1m=2_000_000,
    cached_micros_per_1m=500_000,
    output_micros_per_1m=3_000_000,
    reasoning_micros_per_1m=16_000_000,
)


def usage(
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
) -> Usage:
    return Usage(
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        source="upstream",
    )


@pytest.mark.parametrize(
    ("case", "subject", "price", "expected_micros"),
    [
        ("no cache, no reasoning", usage(100, 0, 50, 0), CHAT_PRICE, 350),
        ("all input cached", usage(100, 100, 50, 0), CHAT_PRICE, 200),
        ("partial cache", usage(100, 30, 50, 0), CHAT_PRICE, 305),
        ("reasoning priced as output when no reasoning rate", usage(100, 0, 80, 30), CHAT_PRICE, 440),
        ("reasoning with its own rate", usage(100, 0, 80, 30), REASONING_PRICE, 830),
        ("zero tokens costs nothing", usage(0, 0, 0, 0), CHAT_PRICE, 0),
        ("cached above input is clamped", usage(10, 999, 0, 0), CHAT_PRICE, 5),
        ("reasoning above output is clamped", usage(0, 0, 10, 999), CHAT_PRICE, 30),
    ],
)
def test_cost_matrix(case: str, subject: Usage, price: Price, expected_micros: int) -> None:
    assert compute_cost_micros(subject, price) == expected_micros, case


def test_cached_tokens_are_not_billed_twice() -> None:
    without_cache = compute_cost_micros(usage(1000, 0, 0, 0), CHAT_PRICE)
    fully_cached = compute_cost_micros(usage(1000, 1000, 0, 0), CHAT_PRICE)
    assert without_cache == 2000
    assert fully_cached == 500
    assert fully_cached < without_cache


def test_reasoning_tokens_are_not_billed_twice() -> None:
    plain = compute_cost_micros(usage(0, 0, 100, 0), CHAT_PRICE)
    split = compute_cost_micros(usage(0, 0, 100, 40), CHAT_PRICE)
    assert plain == 300
    assert split == 300
    assert compute_cost_micros(usage(0, 0, 100, 40), REASONING_PRICE) == 820


def test_cost_rounds_up_to_the_micro() -> None:
    cheap = Price(
        version_id=3,
        currency="CNY",
        input_micros_per_1m=500_000,
        cached_micros_per_1m=0,
        output_micros_per_1m=0,
        reasoning_micros_per_1m=None,
    )
    assert compute_cost_micros(usage(1, 0, 0, 0), cheap) == 1


def test_billable_split_never_goes_negative() -> None:
    parts = billable_split(usage(5, 9, 3, 7))
    assert parts.input_tokens == 0
    assert parts.cached_tokens == 5
    assert parts.output_tokens == 0
    assert parts.reasoning_tokens == 3


def test_reserve_assumes_full_output_budget() -> None:
    reserved = estimate_reserve_micros(usage(100, 0, 0, 0), CHAT_PRICE, max_tokens=1000)
    assert reserved == (100 * 2_000_000 + 1000 * 3_000_000) // TOKENS_PER_PRICE_UNIT
    assert reserved > compute_cost_micros(usage(100, 0, 50, 0), CHAT_PRICE)
