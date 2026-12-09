from __future__ import annotations

from redis.asyncio import Redis

ACQUIRE_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current >= tonumber(ARGV[1]) then return 0 end
local next_value = redis.call('INCR', KEYS[1])
if next_value == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 1
"""

RELEASE_SCRIPT = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current <= 0 then
  redis.call('DEL', KEYS[1])
  return 0
end
return redis.call('DECR', KEYS[1])
"""


def key(deployment_id: int) -> str:
    return f"conc:{deployment_id}"


async def acquire(redis: Redis, deployment_id: int, limit: int, ttl_ms: int) -> bool:
    """Lease a slot. The TTL protects against a crashed request holding it forever."""
    if limit <= 0:
        return True
    result = await redis.eval(ACQUIRE_SCRIPT, 1, key(deployment_id), limit, ttl_ms)
    return int(result) == 1


async def release(redis: Redis, deployment_id: int) -> None:
    await redis.eval(RELEASE_SCRIPT, 1, key(deployment_id))
