"""Let the model answer "how much did we spend on X today" using the gateway's own ledger.

The model has no access to a vendor console. The gateway does — it recorded every request. So the
agent gets one tool that reads `GET /v1/usage`, and the answer stops being a guess.

    python examples/agent_usage.py "今天 deepseek 花了多少"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = "http://127.0.0.1:8080"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_usage",
            "description": "Return this team's LLM spend and token usage per vendor from the gateway ledger",
            "parameters": {
                "type": "object",
                "properties": {"since_hours": {"type": "integer", "description": "Look back this many hours (1-2160)"}},
            },
        },
    }
]


def key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def call_tool(client: httpx.AsyncClient, name: str, arguments: dict[str, Any]) -> str:
    if name != "get_usage":
        return f"unknown tool {name}"
    hours = int(arguments.get("since_hours") or 24)
    response = await client.get(
        f"{GATEWAY}/v1/usage", params={"since_hours": hours}, headers={"Authorization": f"Bearer {key()}"}
    )
    if response.status_code != 200:
        return f"usage lookup failed: HTTP {response.status_code}"
    body = response.json()

    lines = [f"过去 {hours} 小时的用量（来自网关账本）："]
    for row in body["rows"]:
        yuan = row["cost_micros"] / 1_000_000
        lines.append(
            f"- {row['provider']}: {row['requests']} 次请求, "
            f"输入 {row['input_tokens']} / 缓存命中 {row['cached_tokens']} / 输出 {row['output_tokens']} token, "
            f"费用 {row['cost_micros']} 微元（{yuan:.6f} {row['currency']}）"
        )
    if not body["rows"]:
        lines.append("- 窗口内没有记录")
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("question", nargs="?", default="今天 deepseek 花了多少？")
    parser.add_argument("--model", default="chat-qwen-direct")
    args = parser.parse_args()

    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": "你能调用 get_usage 工具查询本团队在各模型厂商上的真实花费。回答必须基于工具返回的数据，"
            "金额要同时给出微元和元，并注明币种。",
        },
        {"role": "user", "content": args.question},
    ]

    async with httpx.AsyncClient(timeout=180) as client:
        for turn in range(1, 5):
            response = await client.post(
                f"{GATEWAY}/v1/chat/completions",
                headers={"Authorization": f"Bearer {key()}"},
                json={"model": args.model, "messages": messages, "tools": TOOLS, "max_tokens": 512},
            )
            body = response.json()
            if response.status_code != 200:
                print("HTTP", response.status_code, body)
                return

            message = body["choices"][0]["message"]
            calls = message.get("tool_calls") or []
            print(f"turn {turn}: {'tool_calls=' + str(len(calls)) if calls else 'final answer'}")
            if not calls:
                print("\n" + (message.get("content") or "").strip())
                return

            messages.append(message)
            for call in calls:
                arguments = json.loads(call["function"]["arguments"] or "{}")
                output = await call_tool(client, call["function"]["name"], arguments)
                print("  tool get_usage ->")
                for line in output.splitlines():
                    print("   ", line)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})


if __name__ == "__main__":
    asyncio.run(main())
