from __future__ import annotations

import asyncio

import pytest

from app import redis_client as redis_module
from app.api.chat import reset_key_cache
from app.config import get_settings
from app.store import db
from app.store.models import Base


def pytest_sessionstart(session: pytest.Session) -> None:
    """Create the schema up front so the suite runs on an empty database.

    Without this the integration tests quietly depended on someone having run `scripts/init_db.py`
    first, which is exactly the kind of hidden step that breaks a fresh clone or a CI runner.
    """
    asyncio.run(_ensure_schema())


async def _ensure_schema() -> None:
    settings = get_settings()
    if not await db.ping(settings):
        return

    engine = db.get_engine(settings)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await db.dispose()


@pytest.fixture(autouse=True)
async def fresh_clients():
    """pytest gives every test its own event loop, so pooled clients must not outlive one."""
    yield
    reset_key_cache()
    await db.dispose()
    await redis_module.close()
