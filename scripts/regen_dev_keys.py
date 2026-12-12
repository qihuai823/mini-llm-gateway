"""Regenerate every virtual key so .dev-keys.json and the live database agree again.

Existing tokens stop working; that is the point — the file had keys from a throwaway database.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import asyncpg

from app.auth.virtual_key import generate_key

DSN = "postgresql://mini:mini@localhost:5432/mini_gw"
ROOT = Path(__file__).resolve().parents[1]
KEYS_FILE = ROOT / ".dev-keys.json"

# The demo key the operator asked for; it reuses the platform team.
DEMO_NAME = "demo-user"


async def main() -> None:
    conn = await asyncpg.connect(DSN)
    tokens: dict[str, str] = {}
    try:
        rows = await conn.fetch("select id, name, team_id from api_keys order by id")
        for row in rows:
            token, digest, prefix = generate_key()
            await conn.execute(
                "update api_keys set key_hash = $1, key_prefix = $2 where id = $3",
                digest,
                prefix,
                row["id"],
            )
            tokens[row["name"]] = token
            print(f"  rotated {row['name']:16} {prefix}…")

        platform_team = await conn.fetchval("select team_id from api_keys where name = 'platform-prod'")
        exists = await conn.fetchval("select id from api_keys where name = $1", DEMO_NAME)
        if exists is None and platform_team is not None:
            token, digest, prefix = generate_key()
            await conn.execute(
                "insert into api_keys (team_id, name, key_prefix, key_hash, status) values ($1, $2, $3, $4, 'active')",
                platform_team,
                DEMO_NAME,
                prefix,
                digest,
            )
            tokens[DEMO_NAME] = token
            print(f"  created {DEMO_NAME:16} {prefix}…")
    finally:
        await conn.close()

    KEYS_FILE.write_text(json.dumps(tokens, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nwrote {len(tokens)} keys to {KEYS_FILE.name}")
    print(f"demo key: {tokens.get(DEMO_NAME, '(missing)')}")


if __name__ == "__main__":
    asyncio.run(main())
