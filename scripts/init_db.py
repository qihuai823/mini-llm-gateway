from __future__ import annotations

import asyncio

from sqlalchemy import text

from app.config import get_settings
from app.store import db
from app.store.models import Base

# `create_all` never alters an existing table, and this project has no migration tool yet.
# These statements keep a database created before the peak-pricing columns usable.
PATCHES = (
    "ALTER TABLE price_versions ADD COLUMN IF NOT EXISTS peak_multiplier_bp INTEGER",
    "ALTER TABLE price_versions ADD COLUMN IF NOT EXISTS peak_windows JSON",
    "ALTER TABLE price_versions ADD COLUMN IF NOT EXISTS peak_weekdays_only BOOLEAN NOT NULL DEFAULT TRUE",
)


async def main() -> None:
    settings = get_settings()
    engine = db.get_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for statement in PATCHES:
            await conn.execute(text(statement))
    await db.dispose()
    print("schema ready")


if __name__ == "__main__":
    asyncio.run(main())
