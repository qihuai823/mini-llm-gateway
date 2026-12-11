"""Probe DashScope (Qwen) through its OpenAI-compatible surface.

Same rules as `probe_deepseek.py`: hit the vendor directly, never through the gateway, keep raw
responses as fixtures, and report what actually happened.

    python scripts/probe_qwen.py [--model qwen3.8-flash]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "docs" / "fixtures" / "qwen"
ENV_FILE = ROOT / ".env"
DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def save(name: str, payload: Any) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    (FIXTURES / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


async def v1_models(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    response = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
    body = response.json()
    ids = [item.get("id") for item in body.get("data", [])]
    save("v1_models", {"status": response.status_code, "count": len(ids), "ids": ids})
    return {"status": response.status_code, "count": len(ids)}


async def v2_nonstream(client: httpx.AsyncClient, base: str, key: str, model: str) -> dict[str, Any]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with exactly one word: ping"}],
        "max_tokens": 16,
    }
    started = time.perf_counter()
    response = await client.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    payload = response.json()
    save("v2_nonstream", {"status": response.status_code, "body": payload, "elapsed_ms": elapsed_ms})
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return {
        "status": response.status_code,
        "usage": usage,
        "elapsed_ms": elapsed_ms,
        "text": (payload.get("choices", [{}])[0].get("message", {}) or {}).get("content", "")[:40],
    }


async def v3_stream(
    client: httpx.AsyncClient, base: str, key: str, model: str, *, include_usage: bool
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "Count from one to five."}],
        "max_tokens": 48,
        "stream": True,
    }
    if include_usage:
        body["stream_options"] = {"include_usage": True}

    events = 0
    usage: Any = None
    ttft_ms: int | None = None
    started = time.perf_counter()

    async with client.stream(
        "POST", f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body
    ) as response:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            events += 1
            if ttft_ms is None:
                ttft_ms = int((time.perf_counter() - started) * 1000)
            chunk = json.loads(data)
            if chunk.get("usage"):
                usage = chunk["usage"]

    save("v3_stream", {"include_usage": include_usage, "events": events, "usage": usage, "ttft_ms": ttft_ms})
    return {"events": events, "usage": usage, "ttft_ms": ttft_ms, "keys": sorted(usage) if usage else []}


async def v4_tools(client: httpx.AsyncClient, base: str, key: str, model: str) -> dict[str, Any]:
    tool = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "What is the weather in Shanghai? Use the tool."}],
        "tools": [tool],
        "tool_choice": "auto",
        "max_tokens": 96,
    }
    response = await client.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
    payload = response.json()
    save("v4_tools", {"status": response.status_code, "body": payload})
    message = (payload.get("choices") or [{}])[0].get("message", {}) if isinstance(payload, dict) else {}
    calls = message.get("tool_calls") or []
    return {
        "status": response.status_code,
        "calls": len(calls),
        "finish": (payload.get("choices") or [{}])[0].get("finish_reason"),
    }


async def v5_bad_model(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    body = {"model": "definitely-not-a-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}
    response = await client.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
    save("v5_bad_model", {"status": response.status_code, "body": response.text})
    return {"status": response.status_code, "body": response.text[:160]}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=None)
    args = parser.parse_args()

    env = load_env()
    key = env.get("QWEN_API_KEY", "")
    if not key:
        raise SystemExit("QWEN_API_KEY missing from .env")
    base = env.get("QWEN_BASE_URL", DEFAULT_BASE).rstrip("/")
    model = args.model or env.get("QWEN_MODEL", "qwen3.8-flash")

    print(f"base  : {base}")
    print(f"model : {model}")
    print()

    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
        models = await v1_models(client, base, key)
        print(f"Q1  /models                 status={models['status']} count={models['count']}")

        nonstream = await v2_nonstream(client, base, key, model)
        print(
            f"Q2  non-stream              status={nonstream['status']} usage={nonstream['usage']} "
            f"({nonstream['elapsed_ms']} ms) -> {nonstream['text']!r}"
        )

        streaming = await v3_stream(client, base, key, model, include_usage=True)
        print(
            f"Q3  stream +include_usage   events={streaming['events']} usage_keys={streaming['keys']} "
            f"ttft={streaming['ttft_ms']} ms"
        )

        default = await v3_stream(client, base, key, model, include_usage=False)
        print(f"Q4  stream default          events={default['events']} usage_keys={default['keys']}")

        tools = await v4_tools(client, base, key, model)
        print(f"Q5  tool calls              status={tools['status']} calls={tools['calls']} finish={tools['finish']}")

        bad = await v5_bad_model(client, base, key)
        print(f"Q6  unknown model           status={bad['status']} body={bad['body']!r}")

    print()
    print(f"fixtures written to {FIXTURES}")


if __name__ == "__main__":
    asyncio.run(main())
