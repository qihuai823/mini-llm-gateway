from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.quota.keys import Budget, ratelimit_key, scope_key, window_start


def daily(reset_at: datetime | None) -> Budget:
    return Budget(
        scope_type="team",
        scope_id=1,
        period="daily",
        limit_micros=1_000,
        soft_limit_micros=None,
        action="block",
        reset_at=reset_at,
    )


def monthly(reset_at: datetime) -> Budget:
    return Budget(
        scope_type="team",
        scope_id=1,
        period="monthly",
        limit_micros=1_000,
        soft_limit_micros=None,
        action="block",
        reset_at=reset_at,
    )


@pytest.mark.parametrize(
    ("reset_at", "expected"),
    [
        (datetime(2026, 3, 2, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)),
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2025, 12, 31, tzinfo=UTC)),
    ],
)
def test_daily_window_opens_one_day_before_reset(reset_at: datetime, expected: datetime) -> None:
    assert window_start(daily(reset_at)) == expected


@pytest.mark.parametrize(
    ("reset_at", "expected"),
    [
        (datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)),
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2025, 12, 1, tzinfo=UTC)),
        (datetime(2024, 3, 1, tzinfo=UTC), datetime(2024, 2, 1, tzinfo=UTC)),
    ],
)
def test_monthly_window_uses_calendar_months(reset_at: datetime, expected: datetime) -> None:
    assert window_start(monthly(reset_at)) == expected


def test_total_period_has_no_window_rollover() -> None:
    budget = Budget(
        scope_type="team",
        scope_id=1,
        period="total",
        limit_micros=1_000,
        soft_limit_micros=None,
        action="block",
        reset_at=None,
    )
    assert window_start(budget) == datetime(1970, 1, 1, tzinfo=UTC)
    assert scope_key(budget).endswith(":total")


def test_scope_key_changes_only_when_the_window_rolls() -> None:
    first = daily(datetime(2026, 3, 2, tzinfo=UTC))
    second = daily(datetime(2026, 3, 2, tzinfo=UTC))
    next_day = daily(datetime(2026, 3, 3, tzinfo=UTC))
    assert scope_key(first) == scope_key(second)
    assert scope_key(first) != scope_key(next_day)


def test_rate_limit_bucket_is_stable_within_a_window() -> None:
    start = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
    slightly_later = datetime(2026, 3, 1, 12, 0, 59, tzinfo=UTC)
    next_window = datetime(2026, 3, 1, 12, 1, 0, tzinfo=UTC)
    assert ratelimit_key(7, 60, start) == ratelimit_key(7, 60, slightly_later)
    assert ratelimit_key(7, 60, start) != ratelimit_key(7, 60, next_window)
    assert ratelimit_key(7, 60, start) != ratelimit_key(8, 60, start)
