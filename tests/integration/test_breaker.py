from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.config import get_settings
from app.redis_client import get_redis
from app.routing import breaker

pytestmark = pytest.mark.asyncio

THRESHOLD = 2
BASE_COOLDOWN = 1_000
MAX_COOLDOWN = 8_000


@pytest.fixture
async def redis():
    client = get_redis(get_settings())
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001  # any connection error means the test cannot run here
        pytest.skip(f"redis unavailable: {str(exc)[:80]}")
    return client


@pytest.fixture
def deployment_id() -> int:
    return uuid.uuid4().int % 10**9


async def fail(redis, deployment_id: int, when: datetime) -> int:
    return await breaker.record_failure(
        redis,
        deployment_id,
        threshold=THRESHOLD,
        base_cooldown_ms=BASE_COOLDOWN,
        max_cooldown_ms=MAX_COOLDOWN,
        now=when,
    )


async def test_breaker_stays_closed_below_the_threshold(redis, deployment_id: int) -> None:
    now = datetime.now(UTC)
    assert await fail(redis, deployment_id, now) == 0
    assert await breaker.allow(redis, deployment_id, now) is True


async def test_breaker_opens_at_the_threshold_and_blocks(redis, deployment_id: int) -> None:
    now = datetime.now(UTC)
    await fail(redis, deployment_id, now)
    cooldown = await fail(redis, deployment_id, now)

    assert cooldown == BASE_COOLDOWN
    assert await breaker.allow(redis, deployment_id, now) is False

    snapshot = await breaker.snapshot(redis, [deployment_id])
    assert snapshot[deployment_id]["state"] == breaker.OPEN


async def test_half_open_lets_exactly_one_probe_through(redis, deployment_id: int) -> None:
    now = datetime.now(UTC)
    await fail(redis, deployment_id, now)
    await fail(redis, deployment_id, now)

    after_cooldown = now + timedelta(milliseconds=BASE_COOLDOWN + 1)
    assert await breaker.allow(redis, deployment_id, after_cooldown) is True
    assert await breaker.allow(redis, deployment_id, after_cooldown) is False


async def test_failed_probe_reopens_with_a_longer_cooldown(redis, deployment_id: int) -> None:
    now = datetime.now(UTC)
    await fail(redis, deployment_id, now)
    await fail(redis, deployment_id, now)
    after_cooldown = now + timedelta(milliseconds=BASE_COOLDOWN + 1)
    await breaker.allow(redis, deployment_id, after_cooldown)

    second_cooldown = await fail(redis, deployment_id, after_cooldown)

    assert second_cooldown == BASE_COOLDOWN * 2
    assert await breaker.allow(redis, deployment_id, after_cooldown) is False


async def test_cooldown_is_capped(redis, deployment_id: int) -> None:
    now = datetime.now(UTC)
    cooldowns = [await fail(redis, deployment_id, now) for _ in range(6)]
    assert max(cooldowns) <= MAX_COOLDOWN


async def test_success_resets_the_breaker(redis, deployment_id: int) -> None:
    now = datetime.now(UTC)
    await fail(redis, deployment_id, now)
    await fail(redis, deployment_id, now)
    assert await breaker.allow(redis, deployment_id, now) is False

    await breaker.record_success(redis, deployment_id)

    assert await breaker.allow(redis, deployment_id, now) is True
    snapshot = await breaker.snapshot(redis, [deployment_id])
    assert snapshot[deployment_id]["state"] == breaker.CLOSED
    assert snapshot[deployment_id]["failures"] == 0
