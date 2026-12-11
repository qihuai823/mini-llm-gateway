"""Capture real upstream usage next to the ledger, so the oracle has something to compare against.

For every sample this sends the same payload twice: once directly to the vendor and once through
the gateway. The gateway's own response carries the usage the vendor returned for that request, so
it is a faithful record — the bytes are forwarded, only the JSON is re-serialised.

    python scripts/eval/capture.py --samples 30
    python scripts/eval/oracle.py --mode fixtures --fixtures docs/fixtures/eval
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
GATEWAY = "http://127.0.0.1:8080"
OUT = ROOT / "docs" / "fixtures" / "eval"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]

PROMPTS = [
    "用一句话解释什么是幂等。",
    "把一个 3 位数乘以 7，只需给出结果。",
    "写一个 SQL 语句查询最近 7 天的订单数。",
    "列出三种常见的缓存失效策略，每个一行。",
    "把 'hello world' 反转，只输出结果。",
]


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key, _, value = stripped.partition("=")
                values[key.strip()] = value.strip()
    return values


def gateway_key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


def save(kind: str, payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    name = f"{kind}-{payload['request_id'][:8]}.json"
    (OUT / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


async def post(client: httpx.AsyncClient, url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    response = await client.post(url, headers=headers, json=body)
    elapsed = round((time.perf_counter() - started) * 1000)
    if response.status_code != 200:
        return {"ok": False, "status": response.status_code, "body": response.text[:200], "ms": elapsed}
    return {
        "ok": True,
        "status": response.status_code,
        "json": response.json(),
        "request_id": response.headers.get("x-mini-request-id"),
        "ms": elapsed,
    }


async def single_turn(
    client: httpx.AsyncClient,
    vendor: dict[str, Any],
    gateway: dict[str, Any],
    prompt: str,
    vendor_model: str,
    alias: str,
    with_direct: bool,
) -> dict[str, Any]:
    body = {"model": alias, "messages": [{"role": "user", "content": prompt}], "max_tokens": 256}
    via = await post(client, gateway["url"], gateway["headers"], body)
    if not via["ok"]:
        return {"ok": False, "detail": via}

    record: dict[str, Any] = {
        "kind": "single",
        "captured_at": datetime.now(UTC).isoformat(),
        "request_id": via["request_id"],
        "alias": alias,
        "vendor_model": vendor_model,
        "usage": via["json"].get("usage") or {},
        "latency_ms": via["ms"],
        "prompt": prompt,
    }

    if with_direct:
        direct = await post(client, vendor["url"], vendor["headers"], {**body, "model": vendor_model})
        record["direct_usage"] = (direct.get("json") or {}).get("usage") if direct["ok"] else None
        record["direct_status"] = direct["status"]

    save("single", record)
    return {"ok": True, "record": record}


async def tool_turn(
    client: httpx.AsyncClient,
    gateway: dict[str, Any],
    prompt: str,
    alias: str,
    vendor_model: str,
) -> list[dict[str, Any]]:
    """Two model calls: ask for a tool, then hand the result back."""
    saved: list[dict[str, Any]] = []
    body: dict[str, Any] = {
        "model": alias,
        "messages": [{"role": "user", "content": prompt}],
        "tools": TOOLS,
        "tool_choice": "auto",
        "max_tokens": 256,
    }

    first = await post(client, gateway["url"], gateway["headers"], body)
    if not first["ok"]:
        return saved

    record = {
        "kind": "tool-1",
        "captured_at": datetime.now(UTC).isoformat(),
        "request_id": first["request_id"],
        "alias": alias,
        "vendor_model": vendor_model,
        "usage": first["json"].get("usage") or {},
        "latency_ms": first["ms"],
        "prompt": prompt,
    }
    save("tool1", record)
    saved.append(record)

    message = first["json"]["choices"][0]["message"]
    calls = message.get("tool_calls") or []
    if not calls:
        return saved

    messages = [{"role": "user", "content": prompt}, message]
    for call in calls:
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": "气温 22 度，AQI 62"})

    second = await post(
        client,
        gateway["url"],
        gateway["headers"],
        {"model": alias, "messages": messages, "tools": TOOLS, "max_tokens": 256},
    )
    if second["ok"]:
        record2 = {
            "kind": "tool-2",
            "captured_at": datetime.now(UTC).isoformat(),
            "request_id": second["request_id"],
            "alias": alias,
            "vendor_model": vendor_model,
            "usage": second["json"].get("usage") or {},
            "latency_ms": second["ms"],
            "prompt": prompt,
        }
        save("tool2", record2)
        saved.append(record2)
    return saved


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--tool-samples", type=int, default=10)
    parser.add_argument("--alias", default="chat-qwen-direct")
    parser.add_argument("--gateway", default=GATEWAY)
    args = parser.parse_args()

    env = load_env()
    vendor_key = env.get("QWEN_API_KEY", "")
    vendor_base = env.get("QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
    if not vendor_key:
        print("QWEN_API_KEY missing from .env")
        return 1

    vendor = {
        "url": f"{vendor_base}/chat/completions",
        "headers": {"Authorization": f"Bearer {vendor_key}"},
    }
    gateway = {
        "url": f"{args.gateway}/v1/chat/completions",
        "headers": {"Authorization": f"Bearer {gateway_key()}"},
    }
    vendor_model = "qwen3.8-flash"

    saved = 0
    failures = 0
    async with httpx.AsyncClient(timeout=180) as client:
        for index in range(args.samples):
            prompt = PROMPTS[index % len(PROMPTS)]
            result = await single_turn(client, vendor, gateway, prompt, vendor_model, args.alias, with_direct=True)
            if result["ok"]:
                saved += 1
                record = result["record"]
                print(
                    f"single {index + 1:2}/{args.samples} rid={record['request_id'][:8]}"
                    f" tokens={record['usage'].get('prompt_tokens')}/{record['usage'].get('completion_tokens')}"
                    f" direct={bool(record.get('direct_usage'))}"
                )
            else:
                failures += 1
                print(f"single {index + 1:2} FAILED {result['detail'].get('status')} {result['detail'].get('body')}")

        for index in range(args.tool_samples):
            records = await tool_turn(client, gateway, "查上海天气，必须调用工具", args.alias, vendor_model)
            saved += len(records)
            print(f"tool   {index + 1:2}/{args.tool_samples} saved={len(records)}")
            if not records:
                failures += 1

    print(f"\nfixtures saved {saved}  failures {failures}  -> {OUT}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
