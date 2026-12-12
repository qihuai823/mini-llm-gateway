"""Rotate a virtual key that has been exposed (printed in a chat, pasted in a ticket, etc.).

The old token stops authenticating immediately; the new one is written to .dev-keys.json only.
"""

import asyncio
import json
import sys
from pathlib import Path

import asyncpg

from app.auth.virtual_key import generate_key

DSN = "postgresql://mini:mini@localhost:5432/mini_gw"
ROOT = Path(__file__).resolve().parents[1]
KEY_FILE = ROOT / ".dev-keys.json"


async def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else "platform-prod"
    token, digest, prefix = generate_key()

    conn = await asyncpg.connect(DSN)
    try:
        updated = await conn.execute(
            "update api_keys set key_hash = $1, key_prefix = $2 where name = $3",
            digest,
            prefix,
            name,
        )
        if updated == "UPDATE 0":
            print(f"no api key named {name!r}")
            raise SystemExit(1)
    finally:
        await conn.close()

    keys = json.loads(KEY_FILE.read_text(encoding="utf-8")) if KEY_FILE.exists() else {}
    keys[name] = token
    KEY_FILE.write_text(json.dumps(keys, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"rotated {name}: prefix {prefix}…  (new token written to .dev-keys.json, not printed here)")


if __name__ == "__main__":
    asyncio.run(main())
