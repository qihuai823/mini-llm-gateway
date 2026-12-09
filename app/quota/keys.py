from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

Period = Literal["daily", "monthly", "total"]


@dataclass(frozen=True, slots=True)
class Budget:
    scope_type: str
    scope_id: int
    period: Period
    limit_micros: int
    soft_limit_micros: int | None
    action: str
    reset_at: datetime | None


class HasClock(Protocol):
    def now(self) -> datetime: ...


def window_start(budget: Budget) -> datetime:
    """The instant the current window opened. Derived from reset_at, not from the wall clock."""
    reset_at = budget.reset_at
    if budget.period == "total" or reset_at is None:
        return datetime(1970, 1, 1, tzinfo=UTC)
    if budget.period == "daily":
        return reset_at - timedelta(days=1)
    return _month_start(_month_start(reset_at) - timedelta(days=1))


def _month_start(moment: datetime) -> datetime:
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def window_token(budget: Budget) -> str:
    """Cache-key fragment that changes when the window rolls over."""
    if budget.reset_at is None:
        return "total"
    return budget.reset_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def scope_key(budget: Budget) -> str:
    return f"{budget.scope_type}:{budget.scope_id}:{budget.period}:{window_token(budget)}"


def spent_key(budget: Budget) -> str:
    return f"budget:spent:{scope_key(budget)}"


def reserved_key(budget: Budget) -> str:
    return f"budget:reserved:{scope_key(budget)}"


def tickets_key(budget: Budget) -> str:
    return f"budget:tickets:{scope_key(budget)}"


def ratelimit_key(api_key_id: int, window_seconds: int, now: datetime) -> str:
    bucket = int(now.timestamp()) // window_seconds
    return f"rl:key:{api_key_id}:{window_seconds}:{bucket}"
