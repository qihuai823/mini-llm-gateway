"""Does routing a request through the gateway change what the model does?

This is the gateway's equivalent of a capability benchmark. A gateway does not solve tasks, so the
honest question is not "how many can it solve" but "does inserting it change the outcome". Two arms,
identical tasks, identical tools, identical model: one calls the vendor directly, one calls the
gateway.

Metrics: task success rate, tool-call count, token consumption, latency. A regression here would
mean the gateway is altering the conversation it forwards.

    python scripts/eval/no_regression.py --tasks 12
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import operator
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.store.db import get_sessionmaker

ROOT = Path(__file__).resolve().parents[2]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MAX_TURNS = 4

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "calc",
            "description": "Evaluate an arithmetic expression with + - * / and parentheses",
            "parameters": {
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "weather",
            "description": "Weather or AQI for a city. Returns temperature and AQI.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    },
]

WEATHER = {"上海": "气温 22 度，AQI 62", "北京": "气温 18 度，AQI 118", "成都": "气温 25 度，AQI 41"}

TASKS: list[dict[str, Any]] = [
    {"id": "calc-1", "prompt": "用 calc 计算 37*19+4，只回答最终数字。", "expect": "707"},
    {"id": "calc-2", "prompt": "用 calc 计算 (128+72)/5，只回答最终数字。", "expect": "40"},
    {"id": "calc-3", "prompt": "用 calc 计算 999*3，只回答最终数字。", "expect": "2997"},
    {"id": "calc-4", "prompt": "用 calc 计算 2*2*2*2*2*2*2*2*2*2，只回答最终数字。", "expect": "1024"},
    {"id": "weather-1", "prompt": "用 weather 查上海的气温，只回答数字。", "expect": "22"},
    {"id": "weather-2", "prompt": "用 weather 查北京的气温，只回答数字。", "expect": "18"},
    {"id": "weather-3", "prompt": "用 weather 查成都的 AQI，只回答数字。", "expect": "41"},
    {"id": "weather-4", "prompt": "用 weather 查上海和北京的 AQI，回答哪个更低，只回答城市名。", "expect": "上海"},
    {"id": "mix-1", "prompt": "先查成都气温，再用 calc 把这个数字乘以 2，只回答最终数字。", "expect": "50"},
    {"id": "mix-2", "prompt": "先查上海气温，再用 calc 加上北京气温，只回答最终数字。", "expect": "40"},
    {"id": "edge-1", "prompt": "用 weather 查广州的天气，如果查不到就回答“无数据”。", "expect": "无数据"},
    {"id": "edge-2", "prompt": "用 calc 计算 10/4，保留一位小数回答。", "expect": "2.5"},
]

_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
}


def safe_calc(expression: str) -> str:
    """Only arithmetic: a tool that runs model-written code must not be able to do anything else."""

    def evaluate(node: ast.AST) -> float:
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return float(_OPERATORS[type(node.op)](evaluate(node.left), evaluate(node.right)))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -evaluate(node.operand)
        raise ValueError("unsupported expression")

    try:
        result = evaluate(ast.parse(expression, mode="eval").body)
    except (ValueError, SyntaxError, ZeroDivisionError) as exc:
        return f"计算失败：{exc}"
    return str(int(result)) if result.is_integer() else str(result)


def run_tool(name: str, arguments: dict[str, Any]) -> str:
    if name == "calc":
        return safe_calc(str(arguments.get("expression", "")))
    if name == "weather":
        return WEATHER.get(str(arguments.get("city", "")), "无数据")
    return f"未知工具 {name}"


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def gateway_key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def run_task(
    client: httpx.AsyncClient,
    *,
    url: str,
    headers: dict[str, str],
    model: str,
    prompt: str,
) -> dict[str, Any]:
    """One agent loop. The only difference between arms is url/model/headers."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    request_ids: list[str] = []
    tool_calls = 0
    tokens_in = tokens_out = 0
    started = time.perf_counter()

    for _turn in range(MAX_TURNS):
        response = await client.post(
            url,
            headers=headers,
            json={
                "model": model,
                "messages": messages,
                "tools": TOOLS,
                "tool_choice": "auto",
                "max_tokens": 512,
                "temperature": 0,
            },
        )
        if response.status_code != 200:
            return {
                "ok": False,
                "error": f"HTTP {response.status_code}",
                "ms": (time.perf_counter() - started) * 1000,
                "tool_calls": tool_calls,
                "in": tokens_in,
                "out": tokens_out,
                "request_ids": request_ids,
            }

        body = response.json()
        usage = body.get("usage") or {}
        tokens_in += int(usage.get("prompt_tokens") or 0)
        tokens_out += int(usage.get("completion_tokens") or 0)
        if rid := response.headers.get("x-mini-request-id"):
            request_ids.append(rid)

        message = body["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if not calls:
            return {
                "ok": True,
                "answer": (message.get("content") or "").strip(),
                "ms": (time.perf_counter() - started) * 1000,
                "tool_calls": tool_calls,
                "in": tokens_in,
                "out": tokens_out,
                "request_ids": request_ids,
            }

        messages.append(message)
        for call in calls:
            name = call["function"]["name"]
            try:
                arguments = json.loads(call["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                arguments = {}
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": run_tool(name, arguments)})
            tool_calls += 1

    return {
        "ok": False,
        "error": "max turns",
        "ms": (time.perf_counter() - started) * 1000,
        "tool_calls": tool_calls,
        "in": tokens_in,
        "out": tokens_out,
        "request_ids": request_ids,
    }


def passed(result: dict[str, Any], expect: str) -> bool:
    if not result.get("ok"):
        return False
    answer = str(result.get("answer", "")).replace(",", "").lower()
    return expect.lower() in answer


async def ledger_cost(request_ids: list[str]) -> tuple[int, str]:
    if not request_ids:
        return 0, ""
    async with get_sessionmaker(get_settings())() as session:
        row = (
            await session.execute(
                text(
                    "select coalesce(sum(cost_micros), 0), coalesce(min(currency), '')"
                    " from spend_logs where request_id = any(:ids)"
                ),
                {"ids": [rid.replace("-", "") for rid in request_ids]},
            )
        ).first()
    return (int(row[0]), str(row[1])) if row else (0, "")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", type=int, default=len(TASKS))
    parser.add_argument("--alias", default="chat-qwen-direct")
    parser.add_argument("--gateway", default="http://127.0.0.1:8080")
    parser.add_argument("--repeat", type=int, default=1, help="run the whole suite N times and average")
    args = parser.parse_args()

    env = load_env()
    vendor_key = env.get("QWEN_API_KEY", "")
    vendor_base = env.get("QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
    vendor_model = "qwen3.8-flash"
    if not vendor_key:
        print("QWEN_API_KEY missing from .env")
        return 1

    tasks = TASKS[: args.tasks]
    di = {"url": f"{vendor_base}/chat/completions", "headers": {"Authorization": f"Bearer {vendor_key}"}}
    gw = {"url": f"{args.gateway}/v1/chat/completions", "headers": {"Authorization": f"Bearer {gateway_key()}"}}

    runs: list[dict[str, float]] = []
    async with httpx.AsyncClient(timeout=180) as client:
        for round_index in range(args.repeat):
            if args.repeat > 1:
                print(f"\n--- round {round_index + 1}/{args.repeat} ---")
            rows: list[dict[str, Any]] = []
            for task in tasks:
                direct = await run_task(client, model=vendor_model, prompt=task["prompt"], **di)
                via = await run_task(client, model=args.alias, prompt=task["prompt"], **gw)
                rows.append({"id": task["id"], "expect": task["expect"], "direct": direct, "gateway": via})
                print(
                    f"{task['id']:10} direct={'PASS' if passed(direct, task['expect']) else 'FAIL'}"
                    f"  gateway={'PASS' if passed(via, task['expect']) else 'FAIL'}"
                    f"  tools={direct.get('tool_calls')}/{via.get('tool_calls')}"
                    f"  tokens={direct.get('in', 0) + direct.get('out', 0)}"
                    f"/{via.get('in', 0) + via.get('out', 0)}"
                )

            all_ids = [rid for row in rows for rid in row["gateway"].get("request_ids", [])]
            cost, currency = await ledger_cost(all_ids)
            runs.append(
                {
                    "direct_pass": sum(1 for row in rows if passed(row["direct"], row["expect"])),
                    "gateway_pass": sum(1 for row in rows if passed(row["gateway"], row["expect"])),
                    "direct_tokens": sum(row["direct"].get("in", 0) + row["direct"].get("out", 0) for row in rows),
                    "gateway_tokens": sum(row["gateway"].get("in", 0) + row["gateway"].get("out", 0) for row in rows),
                    "direct_tools": sum(row["direct"].get("tool_calls", 0) for row in rows),
                    "gateway_tools": sum(row["gateway"].get("tool_calls", 0) for row in rows),
                    "direct_p50": statistics.median([row["direct"]["ms"] for row in rows]),
                    "gateway_p50": statistics.median([row["gateway"]["ms"] for row in rows]),
                    "cost": cost,
                }
            )

    def mean(key: str) -> float:
        return sum(run[key] for run in runs) / len(runs)

    deviations = [
        (run["gateway_tokens"] - run["direct_tokens"]) / run["direct_tokens"] * 100
        for run in runs
        if run["direct_tokens"]
    ]

    print("\n" + "=" * 70)
    if len(runs) > 1:
        print("per-run:")
        for index, run in enumerate(runs, start=1):
            print(
                f"  run {index}: success {int(run['direct_pass'])}/{int(run['gateway_pass'])}"
                f"  tokens {int(run['direct_tokens'])}/{int(run['gateway_tokens'])}"
                f"  tools {int(run['direct_tools'])}/{int(run['gateway_tools'])}"
                f"  p50 {run['direct_p50']:.0f}/{run['gateway_p50']:.0f} ms"
            )
        print()
    print(f"{'':22}{'direct':>12}{'gateway':>12}")
    print(f"{'task success (mean)':22}{mean('direct_pass'):>12.2f}{mean('gateway_pass'):>12.2f}")
    print(f"{'total tokens (mean)':22}{mean('direct_tokens'):>12.0f}{mean('gateway_tokens'):>12.0f}")
    print(f"{'tool calls (mean)':22}{mean('direct_tools'):>12.1f}{mean('gateway_tools'):>12.1f}")
    print(f"{'latency p50 (mean)':22}{mean('direct_p50'):>12.0f}{mean('gateway_p50'):>12.0f}")
    print("=" * 70)
    print(
        f"token deviation   {statistics.mean(deviations):+.1f}% (runs: "
        f"{', '.join(f'{value:+.1f}%' for value in deviations)})"
    )
    print(f"success delta     {mean('gateway_pass') - mean('direct_pass'):+.2f} task(s) per run")
    print(f"ledger cost       {sum(run['cost'] for run in runs):.0f} CNY over {len(runs)} run(s)")
    return 0 if mean("gateway_pass") >= mean("direct_pass") else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
