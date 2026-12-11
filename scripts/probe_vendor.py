"""Find out which vendor this key belongs to by asking the endpoints directly.

Never prints the key: only its length and a coarse fingerprint.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx

CANDIDATES = [
    ("dashscope-cn", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ("dashscope-intl", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    ("dashscope-native", "https://dashscope.aliyuncs.com/api/v1"),
    ("siliconflow", "https://api.siliconflow.cn/v1"),
    ("openai", "https://api.openai.com/v1"),
    ("moonshot", "https://api.moonshot.cn/v1"),
    ("zhipu", "https://open.bigmodel.cn/api/paas/v4"),
    ("deepseek", "https://api.deepseek.com"),
]


def load_key() -> str:
    for line in Path(".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("QWEN_API_KEY="):
            return line.partition("=")[2].strip()
    raise SystemExit("QWEN_API_KEY missing from .env")


async def probe(client: httpx.AsyncClient, name: str, base: str, key: str) -> None:
    try:
        response = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        print(f"{name:18} unreachable ({type(exc).__name__})")
        return

    body = response.text[:100].replace("\n", " ")
    print(f"{name:18} HTTP {response.status_code:<4} {body}")


async def main() -> None:
    key = load_key()
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:12]
    print(f"key: len={len(key)} sha256[:12]={fingerprint}")
    print()
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
        for name, base in CANDIDATES:
            await probe(client, name, base, key)


if __name__ == "__main__":
    asyncio.run(main())
