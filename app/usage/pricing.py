from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.providers.base import Usage

TOKENS_PER_PRICE_UNIT = 1_000_000
BASIS_POINTS = 10_000
MINUTES_PER_DAY = 24 * 60
SATURDAY = 5


@dataclass(frozen=True, slots=True)
class Price:
    """Base rates are charged always; a peak window scales them by `peak_multiplier_bp`.

    DeepSeek halves its rates off-peak, so its rows store the off-peak numbers and a 2x peak
    multiplier. A vendor with a flat rate simply leaves the multiplier unset.
    """

    version_id: int
    currency: str
    input_micros_per_1m: int
    cached_micros_per_1m: int
    output_micros_per_1m: int
    reasoning_micros_per_1m: int | None
    peak_multiplier_bp: int | None = None
    peak_windows: tuple[tuple[int, int], ...] = ()
    peak_weekdays_only: bool = True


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


def is_peak(price: Price, at: datetime | None) -> bool:
    """Whether the request landed inside a peak window. Unknown time counts as off-peak."""
    if price.peak_multiplier_bp is None or not price.peak_windows or at is None:
        return False
    if price.peak_weekdays_only and at.weekday() >= SATURDAY:
        return False

    minute_of_day = at.hour * 60 + at.minute
    return any(start <= minute_of_day < end for start, end in price.peak_windows)


def multiplier_bp(price: Price, at: datetime | None) -> int:
    if price.peak_multiplier_bp is not None and is_peak(price, at):
        return price.peak_multiplier_bp
    return BASIS_POINTS


def compute_cost_micros(usage: Usage, price: Price, at: datetime | None = None) -> int:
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

    # Scale before the single rounding step so peak pricing does not accumulate its own error.
    bp = multiplier_bp(price, at)
    denominator = TOKENS_PER_PRICE_UNIT
    if bp != BASIS_POINTS:
        numerator *= bp
        denominator *= BASIS_POINTS
    return -(-numerator // denominator)


def estimate_reserve_micros(usage: Usage, price: Price, max_tokens: int, at: datetime | None = None) -> int:
    """Upper bound used for budget reservation: expects the full output budget to be spent."""
    worst_case = Usage(
        input_tokens=usage.input_tokens,
        cached_tokens=0,
        output_tokens=max(max_tokens, 0),
        reasoning_tokens=0,
        source="estimated",
    )
    return compute_cost_micros(worst_case, price, at)
