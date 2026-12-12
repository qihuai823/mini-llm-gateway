"""End-to-end check of the flows the Playground buttons drive, against the live gateway."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:8080"


def key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def main() -> None:
    failures: list[str] = []
    headers = {"Authorization": f"Bearer {key()}"}

    async with httpx.AsyncClient(timeout=180) as client:

        def check(name: str, ok: bool, detail: str = "") -> None:
            print(f"  {'ok  ' if ok else 'FAIL'} {name} {detail}")
            if not ok:
                failures.append(name)

        # 1. plain chat (non-stream)
        plain = await client.post(
            f"{BASE}/v1/chat/completions",
            headers=headers,
            json={"model": "chat-qwen-direct", "messages": [{"role": "user", "content": "说一个字"}], "max_tokens": 32},
        )
        body = plain.json() if plain.status_code == 200 else {}
        check("plain chat", plain.status_code == 200, f"HTTP {plain.status_code}")
        check("model echoes alias", body.get("model") == "chat-qwen-direct", str(body.get("model")))

        # 2. streaming chat
        frames = 0
        done = False
        async with client.stream(
            "POST",
            f"{BASE}/v1/chat/completions",
            headers=headers,
            json={
                "model": "chat-qwen-direct",
                "messages": [{"role": "user", "content": "说一个字"}],
                "max_tokens": 32,
                "stream": True,
            },
        ) as stream:
            async for chunk in stream.aiter_text():
                for line in chunk.splitlines():
                    if line.startswith("data:"):
                        frames += 1
                        if line[5:].strip() == "[DONE]":
                            done = True
        check("streaming chat", frames > 2 and done, f"frames={frames} done={done}")

        # 3. tool call (model must ask for get_usage)
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_usage",
                    "description": "usage",
                    "parameters": {"type": "object", "properties": {"since_hours": {"type": "integer"}}},
                },
            }
        ]
        tool_call = await client.post(
            f"{BASE}/v1/chat/completions",
            headers=headers,
            json={
                "model": "chat-qwen-direct",
                "messages": [{"role": "user", "content": "查一下本团队花费"}],
                "tools": tools,
                "max_tokens": 128,
            },
        )
        asked = tool_call.status_code == 200 and (tool_call.json()["choices"][0]["message"].get("tool_calls") or [])
        check("model requests the tool", bool(asked), f"HTTP {tool_call.status_code}")

        usage = (await client.get(f"{BASE}/v1/usage?since_hours=24", headers=headers)).json()
        check(
            "history endpoint", bool(usage.get("rows")), f"providers={[r['provider'] for r in usage.get('rows', [])]}"
        )

        # 4. fault scenarios
        for alias, expected in (("chat-broken", 502), ("chat-fail", 429), ("chat-mock", 200)):
            response = await client.post(
                f"{BASE}/v1/chat/completions",
                headers=headers,
                json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
            )
            # 503 is the breaker doing its job after repeated failures
            ok = response.status_code == expected or (alias == "chat-broken" and response.status_code == 503)
            check(f"fault {alias}", ok, f"HTTP {response.status_code}")

        # 5. request detail fields the panel renders
        if plain.status_code == 200:
            rid = plain.headers["x-mini-request-id"]
            detail = (await client.get(f"{BASE}/v1/requests/{rid}", headers=headers)).json()
            for field in (
                "provider",
                "upstream_model",
                "input_tokens",
                "output_tokens",
                "cost_micros",
                "currency",
                "latency_ms",
                "reserved_micros",
            ):
                check(f"detail has {field}", detail.get(field) is not None)

    if failures:
        print(f"\n{len(failures)} check(s) failed: {failures}")
        raise SystemExit(1)
    print("\nall end-to-end checks passed")


if __name__ == "__main__":
    asyncio.run(main())
