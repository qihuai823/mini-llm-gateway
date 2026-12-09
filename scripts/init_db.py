from __future__ import annotations

import asyncio

from app.config import get_settings
from app.store import db
from app.store.models import Base


async def main() -> None:
    settings = get_settings()
    engine = db.get_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await db.dispose()
    print("schema created")


if __name__ == "__main__":
    asyncio.run(main())
