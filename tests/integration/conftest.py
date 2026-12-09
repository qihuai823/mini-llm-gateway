from __future__ import annotations

import pytest

from app import redis_client as redis_module
from app.store import db


@pytest.fixture(autouse=True)
async def fresh_clients():
    """pytest gives every test its own event loop, so pooled clients must not outlive one."""
    yield
    await db.dispose()
    await redis_module.close()
