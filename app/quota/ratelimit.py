from __future__ import annotations

from datetime import datetime

from redis.asyncio import Redis

from app.quota.keys import ratelimit_key
from app.quota.lua import RATE_LIMIT_SCRIPT


async def allow(redis: Redis, api_key_id: int, *, limit: int, window_seconds: int, now: datetime) -> bool:
    """Fixed window counter. Rejects rather than queueing, and accepts a burst at the boundary."""
    if limit <= 0:
        return True
    key = ratelimit_key(api_key_id, window_seconds, now)
    result = await redis.eval(RATE_LIMIT_SCRIPT, 1, key, limit, window_seconds * 1000)
    return int(result) > 0
