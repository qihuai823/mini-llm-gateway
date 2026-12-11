"""Prove that a real second vendor takes over when the first is unreachable.

Points the DeepSeek deployments at a dead address, sends one request, and prints what the ledger
recorded. Restores the original addresses afterwards.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.store.db import get_sessionmaker

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = "http://127.0.0.1:8080"
DEAD = "http://127.0.0.1:9"  # discard port: accepting nothing, so the connection is refused


def key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def set_base_url(url: str) -> None:
    async with get_sessionmaker(get_settings())() as session:
        await session.execute(
            text("update provider_credentials set base_url = :url where provider = 'deepseek'"),
            {"url": url},
        )
        await session.commit()


async def latest_ledger() -> tuple[object, ...] | None:
    async with get_sessionmaker(get_settings())() as session:
        row = (
            await session.execute(
                text(
                    "select alias, provider, upstream_model, attempts, status, cost_micros, currency "
                    "from spend_logs order by id desc limit 1"
                )
            )
        ).first()
        return tuple(row) if row is not None else None


async def main() -> None:
    async with httpx.AsyncClient(timeout=120) as client:
        headers = {"Authorization": f"Bearer {key()}"}
        payload = {"model": "chat-fast", "messages": [{"role": "user", "content": "reply with: ok"}], "max_tokens": 16}

        print("== 正常情况（DeepSeek 优先）==")
        live = await client.post(f"{GATEWAY}/v1/chat/completions", headers=headers, json=payload)
        print(f"HTTP {live.status_code} provider={live.json().get('x-provider', '(not exposed)')}")
        print("ledger:", await latest_ledger())

        print()
        print("== 把 DeepSeek 两个部署都指向死地址 ==")
        await set_base_url(DEAD)
        try:
            broken = await client.post(f"{GATEWAY}/v1/chat/completions", headers=headers, json=payload)
            print(f"HTTP {broken.status_code}")
            if broken.status_code == 200:
                body = broken.json()
                print("answer:", (body["choices"][0]["message"].get("content") or "")[:80])
            else:
                print("error:", broken.text[:200])
            print("ledger:", await latest_ledger())
        finally:
            await set_base_url("https://api.deepseek.com")
            print()
            print("== 已恢复 DeepSeek 地址 ==")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
