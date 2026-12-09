from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

from redis.asyncio import Redis

CLOSED: Final = "closed"
OPEN: Final = "open"
HALF_OPEN: Final = "half_open"

ALLOW_SCRIPT = """
local state = redis.call('HGET', KEYS[1], 'state')
if not state then return 1 end
if state == 'closed' then return 1 end
local now = tonumber(ARGV[1])
if state == 'open' then
  local opened_at = tonumber(redis.call('HGET', KEYS[1], 'opened_at') or '0')
  local cooldown = tonumber(redis.call('HGET', KEYS[1], 'cooldown_ms') or '0')
  if now >= opened_at + cooldown then
    redis.call('HSET', KEYS[1], 'state', 'half_open', 'probe', '1')
    return 1
  end
  return 0
end
local probe = tonumber(redis.call('HGET', KEYS[1], 'probe') or '0')
if probe == 0 then
  redis.call('HSET', KEYS[1], 'probe', '1')
  return 1
end
return 0
"""

FAILURE_SCRIPT = """
local failures = redis.call('HINCRBY', KEYS[1], 'failures', 1)
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
local threshold = tonumber(ARGV[1])
if state == 'half_open' or failures >= threshold then
  local opens = redis.call('HINCRBY', KEYS[1], 'opens', 1)
  local cooldown = tonumber(ARGV[2]) * (2 ^ (opens - 1))
  local cap = tonumber(ARGV[3])
  if cooldown > cap then cooldown = cap end
  redis.call('HSET', KEYS[1], 'state', 'open', 'opened_at', ARGV[4], 'cooldown_ms', cooldown, 'probe', '0')
  redis.call('PEXPIRE', KEYS[1], math.floor(cooldown) + 3600000)
  return math.floor(cooldown)
end
return 0
"""

SUCCESS_SCRIPT = """
redis.call('HSET', KEYS[1], 'state', 'closed', 'failures', 0, 'probe', 0, 'opens', 0)
return 1
"""


def key(deployment_id: int) -> str:
    return f"cb:{deployment_id}"


def _now_ms(now: datetime | None = None) -> int:
    return int((now or datetime.now(UTC)).timestamp() * 1000)


async def allow(redis: Redis, deployment_id: int, now: datetime | None = None) -> bool:
    result = await redis.eval(ALLOW_SCRIPT, 1, key(deployment_id), _now_ms(now))
    return int(result) == 1


async def record_failure(
    redis: Redis,
    deployment_id: int,
    *,
    threshold: int,
    base_cooldown_ms: int,
    max_cooldown_ms: int,
    now: datetime | None = None,
) -> int:
    """Returns the cooldown that was applied, or 0 when the breaker stayed closed."""
    result = await redis.eval(
        FAILURE_SCRIPT,
        1,
        key(deployment_id),
        threshold,
        base_cooldown_ms,
        max_cooldown_ms,
        _now_ms(now),
    )
    return int(result)


async def record_success(redis: Redis, deployment_id: int) -> None:
    await redis.eval(SUCCESS_SCRIPT, 1, key(deployment_id))


async def snapshot(redis: Redis, deployment_ids: list[int]) -> dict[int, dict[str, Any]]:
    async with redis.pipeline(transaction=False) as pipe:
        for deployment_id in deployment_ids:
            pipe.hgetall(key(deployment_id))
        raw = await pipe.execute()

    states: dict[int, dict[str, Any]] = {}
    for deployment_id, fields in zip(deployment_ids, raw, strict=True):
        states[deployment_id] = {
            "state": fields.get("state", CLOSED) if isinstance(fields, dict) else CLOSED,
            "failures": int(fields.get("failures", 0) or 0) if isinstance(fields, dict) else 0,
            "cooldown_ms": int(fields.get("cooldown_ms", 0) or 0) if isinstance(fields, dict) else 0,
            "opened_at": int(fields.get("opened_at", 0) or 0) if isinstance(fields, dict) else 0,
        }
    return states


async def filter_available(redis: Redis, deployment_ids: list[int], now: datetime | None = None) -> set[int]:
    available: set[int] = set()
    for deployment_id in deployment_ids:
        if await allow(redis, deployment_id, now):
            available.add(deployment_id)
    return available
