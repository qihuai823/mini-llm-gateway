"""Sanity check the three fixes against the real vendor.

G4 proof: the vendor rejects n=2 while thinking is on. Before the fix the gateway dropped `n` and
returned 200; after the fix it forwards `n` and the vendor's rejection surfaces.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.store.db import get_sessionmaker

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = "http://127.0.0.1:8080"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]


def key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def last_ledger() -> tuple[object, ...] | None:
    async with get_sessionmaker(get_settings())() as session:
        row = (
            await session.execute(
                text(
                    "select status, estimated, incomplete, ttft_ms, attempts,"
                    " input_tokens, output_tokens, cost_micros from spend_logs order by id desc limit 1"
                )
            )
        ).first()
        return tuple(row) if row is not None else None


async def main() -> None:
    async with httpx.AsyncClient(timeout=180) as client:
        headers = {"Authorization": f"Bearer {key()}"}

        print("== G4: n=2 must now reach the vendor (which rejects it) ==")
        two = await client.post(
            f"{GATEWAY}/v1/chat/completions",
            headers=headers,
            json={
                "model": "chat-qwen-direct",
                "messages": [{"role": "user", "content": "说一个字"}],
                "n": 2,
                "max_tokens": 16,
            },
        )
        print(f"HTTP {two.status_code} code={two.json().get('error', {}).get('code')}")
        print("ledger:", await last_ledger())

        print("\n== G5/G9: streaming tool call ==")
        stream = await client.post(
            f"{GATEWAY}/v1/chat/completions",
            headers=headers,
            json={
                "model": "chat-qwen-direct",
                "messages": [{"role": "user", "content": "查上海天气，必须用工具"}],
                "tools": TOOLS,
                "tool_choice": "auto",
                "stream": True,
                "max_tokens": 128,
            },
        )
        frames = [line for line in stream.text.splitlines() if line.startswith("data:")]
        tool_frames = sum(1 for frame in frames if '"tool_calls"' in frame)
        print(f"HTTP {stream.status_code} frames={len(frames)} tool_call_frames={tool_frames}")
        await asyncio.sleep(1.5)  # the ledger write happens in the generator's finally block
        print("ledger:", await last_ledger())


if __name__ == "__main__":
    asyncio.run(main())
