from __future__ import annotations

from redis.asyncio import Redis

from app.config import Settings

_redis: Redis | None = None


def get_redis(settings: Settings) -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=settings.redis_max_connections,
        )
    return _redis


async def ping(settings: Settings) -> bool:
    try:
        return bool(await get_redis(settings).ping())
    except Exception:
        return False


async def close() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None
