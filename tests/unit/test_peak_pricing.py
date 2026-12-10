"""DeepSeek halves its rates off-peak. These tests pin how that is expressed.

Base columns hold the off-peak price; a peak window scales it. One rounding step only.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.config import get_settings
from app.providers.base import ChatRequest, Usage
from app.quota.budget import estimate_micros
from app.usage.pricing import Price, compute_cost_micros, is_peak, multiplier_bp

FLASH = Price(
    version_id=1,
    currency="USD",
    input_micros_per_1m=150_000,
    cached_micros_per_1m=3_000,
    output_micros_per_1m=600_000,
    reasoning_micros_per_1m=None,
    peak_multiplier_bp=20_000,
    peak_windows=((60, 240), (360, 600)),
    peak_weekdays_only=True,
)

FLAT = Price(
    version_id=2,
    currency="USD",
    input_micros_per_1m=150_000,
    cached_micros_per_1m=3_000,
    output_micros_per_1m=600_000,
    reasoning_micros_per_1m=None,
)

ONE_MILLION_EACH = Usage(input_tokens=1_000_000, cached_tokens=0, output_tokens=1_000_000, reasoning_tokens=0)


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def test_weekday_noon_is_off_peak() -> None:
    assert is_peak(FLASH, utc(10, 12)) is False


@pytest.mark.parametrize("hour,minute", [(1, 0), (3, 59), (6, 0), (9, 59)])
def test_inside_a_window_is_peak(hour: int, minute: int) -> None:
    assert is_peak(FLASH, utc(10, hour, minute)) is True


@pytest.mark.parametrize("hour", [0, 4, 5, 10, 23])
def test_window_edges_are_exclusive(hour: int) -> None:
    assert is_peak(FLASH, utc(10, hour)) is False


def test_weekend_is_off_peak_even_inside_a_window() -> None:
    saturday = utc(5, 2)
    assert saturday.weekday() >= 5
    assert is_peak(FLASH, saturday) is False


def test_unknown_timestamp_is_off_peak() -> None:
    assert is_peak(FLASH, None) is False
    assert multiplier_bp(FLASH, None) == 10_000


def test_peak_costs_exactly_double() -> None:
    off_peak = compute_cost_micros(ONE_MILLION_EACH, FLASH, utc(10, 12))
    peak = compute_cost_micros(ONE_MILLION_EACH, FLASH, utc(10, 2))

    assert off_peak == 750_000  # $0.15 input + $0.60 output, per 1M tokens
    assert peak == 1_500_000
    assert peak == off_peak * 2


def test_flat_prices_ignore_time() -> None:
    assert compute_cost_micros(ONE_MILLION_EACH, FLAT, utc(10, 2)) == compute_cost_micros(
        ONE_MILLION_EACH, FLAT, utc(10, 12)
    )


def test_peak_scaling_happens_before_rounding() -> None:
    """A tiny request must not round up twice and pay more than double."""
    tiny = Usage(input_tokens=1, cached_tokens=0, output_tokens=0, reasoning_tokens=0)
    off_peak = compute_cost_micros(tiny, FLASH, utc(10, 12))
    peak = compute_cost_micros(tiny, FLASH, utc(10, 2))

    assert off_peak == 1  # ceil(150_000 * 1 / 1_000_000) = 1
    assert peak == 1  # 0.3 micros still rounds up to 1, not to 2 of a different unit


def test_budget_reservation_also_pays_peak_rates() -> None:
    """Reserving at the off-peak rate let a peak request spend twice its reservation."""
    request = ChatRequest(alias="chat-fast", messages=({"role": "user", "content": "hi"},), max_tokens=100)
    settings = get_settings()

    off_peak = estimate_micros(FLASH, request, settings, at=utc(10, 12))
    peak = estimate_micros(FLASH, request, settings, at=utc(10, 2))

    assert peak == off_peak * 2
    assert peak > 0
