from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis

from app import redis_client as redis_module
from app.config import get_settings
from app.quota import ratelimit
from app.quota.budget import release, reserve, settle, sweep_expired_tickets, utc_now
from app.quota.keys import Budget, reserved_key, spent_key
from app.redis_client import get_redis

pytestmark = pytest.mark.asyncio

LIMIT = 1_000


@pytest.fixture
async def redis():
    client = get_redis(get_settings())
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001  # any connection error means the test cannot run here
        pytest.skip(f"redis unavailable: {str(exc)[:80]}")
    yield client
    # The client is a module singleton bound to this test's event loop; drop it before the loop closes.
    await redis_module.close()


@pytest.fixture
def budget() -> Budget:
    return Budget(
        scope_type="team",
        scope_id=uuid.uuid4().int % 10**9,
        period="daily",
        limit_micros=LIMIT,
        soft_limit_micros=800,
        action="block",
        reset_at=datetime(2030, 1, 2, tzinfo=UTC),
    )


async def test_reservations_stop_at_the_limit(redis, budget: Budget) -> None:
    first = await reserve(redis, budget, 400, ttl_ms=60_000, now=utc_now())
    second = await reserve(redis, budget, 400, ttl_ms=60_000, now=utc_now())
    third = await reserve(redis, budget, 400, ttl_ms=60_000, now=utc_now())

    assert first is not None
    assert second is not None
    assert third is None


async def test_settle_refunds_the_unused_part(redis, budget: Budget) -> None:
    reservation = await reserve(redis, budget, 400, ttl_ms=60_000, now=utc_now())
    assert reservation is not None

    await settle(redis, reservation, 100)

    spent = int(await redis.get(spent_key(budget)) or 0)
    reserved = int(await redis.get(reserved_key(budget)) or 0)
    assert spent == 100
    assert reserved == 0


async def test_release_charges_nothing(redis, budget: Budget) -> None:
    reservation = await reserve(redis, budget, 500, ttl_ms=60_000, now=utc_now())
    assert reservation is not None

    await release(redis, reservation)

    assert int(await redis.get(spent_key(budget)) or 0) == 0
    assert int(await redis.get(reserved_key(budget)) or 0) == 0


async def test_concurrent_reservations_never_overspend(redis) -> None:
    budget = Budget(
        scope_type="team",
        scope_id=uuid.uuid4().int % 10**9,
        period="daily",
        limit_micros=20,
        soft_limit_micros=None,
        action="block",
        reset_at=datetime(2030, 1, 2, tzinfo=UTC),
    )
    now = utc_now()
    results = await asyncio.gather(*[reserve(redis, budget, 1, ttl_ms=60_000, now=now) for _ in range(50)])

    granted = [result for result in results if result is not None]
    assert len(granted) == 20
    assert int(await redis.get(reserved_key(budget)) or 0) == 20


async def test_expired_tickets_are_released(redis, budget: Budget) -> None:
    expired = await reserve(redis, budget, 700, ttl_ms=-1_000, now=utc_now())
    assert expired is not None
    assert int(await redis.get(reserved_key(budget)) or 0) == 700

    released = await sweep_expired_tickets(redis, utc_now() + timedelta(seconds=1))

    assert released >= 1
    assert int(await redis.get(reserved_key(budget)) or 0) == 0


async def test_settle_is_idempotent(redis, budget: Budget) -> None:
    """A retried settle must not charge twice."""
    reservation = await reserve(redis, budget, 400, ttl_ms=60_000, now=utc_now())
    assert reservation is not None

    await settle(redis, reservation, 100)
    await settle(redis, reservation, 999)

    assert int(await redis.get(spent_key(budget)) or 0) == 100
    assert int(await redis.get(reserved_key(budget)) or 0) == 0


async def test_two_hundred_concurrent_reservations_against_fifty_units(redis) -> None:
    """The number quoted on the resume: 200 concurrent claims, budget for 50."""
    settings = get_settings()
    client = Redis.from_url(settings.redis_url, decode_responses=True, max_connections=256)
    budget = Budget(
        scope_type="team",
        scope_id=uuid.uuid4().int % 10**9,
        period="daily",
        limit_micros=50,
        soft_limit_micros=None,
        action="block",
        reset_at=datetime(2030, 1, 2, tzinfo=UTC),
    )
    now = utc_now()
    try:
        results = await asyncio.gather(*[reserve(client, budget, 1, ttl_ms=60_000, now=now) for _ in range(200)])
        granted = [result for result in results if result is not None]

        assert len(granted) == 50
        assert int(await client.get(reserved_key(budget)) or 0) == 50

        for reservation in granted:
            await settle(client, reservation, 1)
        assert int(await client.get(spent_key(budget)) or 0) == 50
        assert int(await client.get(reserved_key(budget)) or 0) == 0
    finally:
        await client.aclose()


async def test_rate_limit_rejects_past_the_quota(redis) -> None:
    api_key_id = uuid.uuid4().int % 10**9
    now = utc_now()

    allowed = [await ratelimit.allow(redis, api_key_id, limit=2, window_seconds=60, now=now) for _ in range(3)]

    assert allowed == [True, True, False]
