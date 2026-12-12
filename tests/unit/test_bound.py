"""Admission bounds: byte proof, declared model caps, and the strict/admit/off split."""

from __future__ import annotations

import json

import pytest

from app.quota.budget import Reservation
from app.usage.bound import PREMISE, Unprovable, byte_input_bound, declared_output_bound, strict_bound
from app.usage.pricing import Price


def price(**overrides: object) -> Price:
    base = {
        "version_id": 1,
        "currency": "CNY",
        "input_micros_per_1m": 800_000,
        "cached_micros_per_1m": 100_000,
        "output_micros_per_1m": 2_700_000,
        "reasoning_micros_per_1m": 2_700_000,
        "peak_multiplier_bp": 10_000,
        "peak_windows": (),
        "peak_weekdays_only": False,
        "max_output_tokens": 8192,
        "max_reasoning_tokens": 0,
    }
    base.update(overrides)
    return Price(**base)  # type: ignore[arg-type]


MESSAGES = [{"role": "user", "content": "你好"}]
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_usage",
            "description": "usage",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


def test_the_byte_bound_dominates_the_heuristic() -> None:
    from app.usage.estimate import estimate_messages_tokens

    messages = [{"role": "user", "content": "这是一段中文"}]
    bound = byte_input_bound(messages, None)
    heuristic = estimate_messages_tokens(messages)

    assert bound >= heuristic, "the byte bound must not be smaller than the estimate"
    assert bound >= len("这是一段中文".encode())


def test_tools_are_part_of_the_billable_input() -> None:
    without = byte_input_bound(MESSAGES, None)
    with_tools = byte_input_bound(MESSAGES, TOOLS)

    assert with_tools > without + 100, "tool schemas are billed and must widen the bound"


def test_the_bound_never_shrinks_when_input_grows() -> None:
    small = byte_input_bound([{"role": "user", "content": "a"}], None)
    larger = byte_input_bound([{"role": "user", "content": "a" * 1000}], None)
    longer_history = byte_input_bound([{"role": "user", "content": "a"}] * 5, None)

    assert larger > small
    assert longer_history > small


def test_multimodal_content_is_unprovable() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ],
        }
    ]
    with pytest.raises(Unprovable) as caught:
        byte_input_bound(messages, None)
    assert caught.value.reason == "multimodal_content"


def test_output_bound_requires_a_declared_cap() -> None:
    with pytest.raises(Unprovable) as caught:
        declared_output_bound(price(max_output_tokens=None), 128, None)
    assert caught.value.reason == "model_output_cap_undeclared"


def test_output_bound_requires_a_declared_reasoning_cap() -> None:
    with pytest.raises(Unprovable) as caught:
        declared_output_bound(price(max_reasoning_tokens=None), 128, None)
    assert caught.value.reason == "reasoning_cap_undeclared"


def test_max_tokens_never_substitutes_for_a_reasoning_bound() -> None:
    # A model declaring 0 reasoning tokens is fine; declaring nothing is not.
    visible, reasoning = declared_output_bound(price(max_reasoning_tokens=0), 1, None)
    assert visible == 1
    assert reasoning == 0


def test_requested_max_tokens_is_clamped_by_the_declared_cap() -> None:
    visible, _ = declared_output_bound(price(max_output_tokens=100), 5000, None)
    assert visible == 100


def test_multiple_candidates_multiply_the_output_bound() -> None:
    one = declared_output_bound(price(max_reasoning_tokens=10), 100, 1)
    three = declared_output_bound(price(max_reasoning_tokens=10), 100, 3)

    assert three == (one[0] * 3, one[1] * 3)


def test_strict_bound_composes_and_is_marked_provable() -> None:
    bound = strict_bound(price(), MESSAGES, TOOLS, 256, None)

    assert bound.provable is True
    assert bound.basis == "bytes"
    assert bound.input_tokens > 0
    assert bound.output_tokens == 256
    assert bound.reasoning_tokens == 0


def test_strict_bound_refuses_without_a_price() -> None:
    with pytest.raises(Unprovable) as caught:
        strict_bound(None, MESSAGES, None, 256, None)
    assert caught.value.reason == "price_missing"


def test_the_premise_is_stated() -> None:
    assert "byte-level BPE" in PREMISE
    assert "conservative" in PREMISE


def test_reservation_carries_the_provenance() -> None:
    reservation = Reservation(
        budget=None,  # type: ignore[arg-type]
        amount_micros=10,
        ticket_id="t",
        bound_basis="bytes",
        estimated_input_tokens=100,
        output_bound_tokens=20,
    )
    assert json.dumps({"basis": reservation.bound_basis}) == '{"basis": "bytes"}'
