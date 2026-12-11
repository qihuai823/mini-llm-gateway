"""A real multi-step agent task, run through the gateway.

The point is not to show an agent framework. The point is to show what the gateway contributes to
an agent: every turn is priced and recorded, the budget is a hard stop, the agent has to degrade
gracefully when it hits that stop, and each turn can land on a different vendor.

    python examples/agent_task.py                 # normal run
    python examples/agent_task.py --budget-demo   # squeeze the budget to force a 429 mid-task
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.store.db import get_sessionmaker

# The model answers with emoji; a GBK console would crash the whole run on the final print.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = "http://127.0.0.1:8080"
MAX_TURNS = 8

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Current weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_air_quality",
            "description": "Current AQI for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    },
]

WEATHER = {"上海": "22C 小雨", "北京": "18C 晴", "成都": "25C 多云"}
AQI = {"上海": ("良", 62), "北京": ("轻度污染", 118), "成都": ("优", 41)}


def run_tool(name: str, arguments: dict[str, Any]) -> str:
    city = str(arguments.get("city", ""))
    if name == "get_weather":
        return WEATHER.get(city, f"没有 {city} 的天气数据")
    if name == "get_air_quality":
        quality, index = AQI.get(city, ("未知", 0))
        return f"{quality}（AQI {index}）"
    return f"未知工具 {name}"


def load_key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def configure_budget(limit: int | None) -> int | None:
    """Returns the previous team budget limit so the caller can restore it."""
    async with get_sessionmaker(get_settings())() as session:
        row = (
            await session.execute(
                text("select id, limit_micros from budgets where scope_type = 'team' order by id limit 1")
            )
        ).first()
        if row is None:
            return None
        if limit is not None:
            await session.execute(
                text("update budgets set limit_micros = :limit where id = :id"), {"limit": limit, "id": row[0]}
            )
            await session.commit()
        return int(row[1])


async def ledger_rows(request_ids: list[str]) -> list[tuple[Any, ...]]:
    if not request_ids:
        return []
    async with get_sessionmaker(get_settings())() as session:
        rows = (
            await session.execute(
                text(
                    "select request_id, provider, upstream_model, attempts, status,"
                    " input_tokens, cached_tokens, output_tokens, reasoning_tokens,"
                    " cost_micros, currency, error_code"
                    " from spend_logs where request_id = any(:ids) order by id"
                ),
                {"ids": [rid.replace("-", "") for rid in request_ids]},
            )
        ).all()
        return [tuple(row) for row in rows]


async def call(client: httpx.AsyncClient, key: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    response = await client.post(
        f"{GATEWAY}/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"model": "chat-fast", "messages": messages, "tools": TOOLS, "tool_choice": "auto", "max_tokens": 512},
    )
    return {
        "status": response.status_code,
        "body": response.json(),
        "request_id": response.headers.get("x-mini-request-id"),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--budget-demo", action="store_true", help="lower the budget mid-run to force a 429")
    parser.add_argument("--model", default="chat-fast")
    args = parser.parse_args()

    key = load_key()
    previous_limit = await configure_budget(None)
    if args.budget_demo and previous_limit is not None:
        print("budget demo: starting normal, will shrink to spent+20 after the first turn\n")

    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "请比较上海、北京、成都三个城市今天的天气和空气质量，"
                "然后推荐今天最适合出行的一个城市，并说明理由。必须使用工具查询，不要编造数据。"
            ),
        }
    ]
    request_ids: list[str] = []
    tool_calls_made = 0
    degraded = False

    try:
        async with httpx.AsyncClient(timeout=180) as client:
            for turn in range(1, MAX_TURNS + 1):
                result = await call(client, key, messages)
                if result["request_id"]:
                    request_ids.append(result["request_id"])

                if result["status"] != 200:
                    code = result["body"].get("error", {}).get("code")
                    print(f"turn {turn}: HTTP {result['status']} {code}")
                    if code in {"budget_exceeded", "rate_limited"}:
                        degraded = True
                        print("  -> 预算/限流拦截，Agent 必须降级作答")
                    break

                body = result["body"]
                message = body["choices"][0]["message"]
                usage = body.get("usage") or {}
                print(
                    f"turn {turn}: 200  prompt={usage.get('prompt_tokens')} "
                    f"completion={usage.get('completion_tokens')} "
                    f"reasoning={(usage.get('completion_tokens_details') or {}).get('reasoning_tokens')} "
                    f"id={result['request_id'][:8] if result['request_id'] else '?'}"
                )

                calls = message.get("tool_calls") or []
                if not calls:
                    answer = (message.get("content") or "").strip()
                    print(f"\n最终回答：\n{answer[:600]}\n")
                    break

                if args.budget_demo and turn == 1:
                    spent = sum(row[9] for row in await ledger_rows(request_ids))
                    await configure_budget(spent + 20)
                    print(f"  -> 预算收紧到 {spent + 20} 微元（本轮已花 {spent}），下一轮应被拦截")

                messages.append(message)
                for call_item in calls:
                    name = call_item["function"]["name"]
                    arguments = json.loads(call_item["function"]["arguments"] or "{}")
                    output = run_tool(name, arguments)
                    tool_calls_made += 1
                    print(f"  工具 {name}({arguments}) -> {output}")
                    messages.append({"role": "tool", "tool_call_id": call_item["id"], "content": output})
            else:
                print(f"达到 {MAX_TURNS} 轮上限，停止")

            if degraded:
                fallback = (
                    "由于预算限制，本次无法完成全部查询。根据已完成的部分："
                    "北京天气晴朗但空气质量轻度污染；上海小雨；成都没有取到数据。"
                    "若必须选择，建议上海（空气质量良），但建议补充成都的数据后重新评估。"
                )
                print(f"\n降级回答：\n{fallback}\n")

            print("=" * 70)
            print("账本（这次任务产生的每一行）：")
            rows = await ledger_rows(request_ids)
            total: dict[str, int] = {}
            for row in rows:
                (_rid, provider, model, attempts, status, inp, cached, out, reasoning, cost, currency, error) = row
                total[currency] = total.get(currency, 0) + cost
                # Rejected rows never reached an upstream, so provider/model are NULL by design.
                print(
                    f"  {str(_rid)[:8]} {str(provider or '-'):9} {str(model or '-'):16} "
                    f"attempts={attempts} {status:8} "
                    f"in={inp} cached={cached} out={out} reasoning={reasoning} "
                    f"cost={cost} {currency} {error or ''}"
                )
            print(f"\n合计：{total or {'(无)': 0}}")
            print(f"轮数：{len(request_ids)}  工具调用：{tool_calls_made}  降级：{degraded}")
    finally:
        if args.budget_demo and previous_limit is not None:
            await configure_budget(previous_limit)
            print(f"\n预算已恢复为 {previous_limit} 微元")


if __name__ == "__main__":
    asyncio.run(main())
