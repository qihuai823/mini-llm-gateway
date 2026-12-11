from __future__ import annotations

import asyncio

from app.config import get_settings
from app.store import db
from app.store.models import Base


def pytest_sessionstart(session) -> None:
    """Create the schema before anything runs, on an empty database too.

    This lives at the tests/ root because a session hook defined in a sub-directory conftest is not
    guaranteed to fire. It used to sit in tests/integration/ and silently return when the database
    was not reachable yet, which is exactly how CI ended up with no tables.
    """
    asyncio.run(_ensure_schema())


async def _ensure_schema() -> None:
    settings = get_settings()
    if not await db.ping(settings):
        raise RuntimeError(
            "database unreachable: run `docker compose up -d postgres redis` or set MINI_GW_DATABASE_URL"
        )

    engine = db.get_engine(settings)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await db.dispose()
