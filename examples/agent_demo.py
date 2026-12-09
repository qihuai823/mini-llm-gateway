"""A minimal tool-calling agent that talks to the gateway exactly like it would talk to OpenAI.

Three scenarios, all against a running gateway:

  tools   a real tool-calling loop (model asks for a tool, we run it, model answers)
  fault   the primary deployment fails and the breaker takes over
  budget  the team budget runs out mid-run

Usage:
    PROD_KEY=sk-mini-... python examples/agent_demo.py --scenario tools
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from typing import Any

import httpx

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080")

WEATHER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Look up the current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}

FAKE_WEATHER = {"Shanghai": "22C, light rain", "Beijing": "18C, clear"}


def get_weather(city: str) -> str:
    """A real tool would call an API; this one is deterministic so the demo is reproducible."""
    return FAKE_WEATHER.get(city, f"no data for {city}")


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


async def chat(client: httpx.AsyncClient, key: str, payload: dict[str, Any]) -> httpx.Response:
    return await client.post(f"{GATEWAY}/v1/chat/completions", headers=auth(key), json=payload)


async def scenario_tools(client: httpx.AsyncClient, key: str, model: str) -> None:
    print("== tool calling ==")
    messages: list[dict[str, Any]] = [{"role": "user", "content": "What is the weather in Shanghai?"}]

    first = await chat(
        client, key, {"model": model, "messages": messages, "tools": [WEATHER_TOOL], "tool_choice": "auto"}
    )
    print(f"turn 1 -> HTTP {first.status_code}, request {first.headers.get('x-mini-request-id', '?')[:12]}")
    if first.status_code != 200:
        print("  gateway said:", first.text[:300])
        return

    body = first.json()
    message = body["choices"][0]["message"]
    calls = message.get("tool_calls") or []
    print(f"  model asked for {len(calls)} tool call(s)")
    if not calls:
        print("  model answered directly:", (message.get("content") or "")[:160])
        return

    messages.append(message)
    for call in calls:
        name = call["function"]["name"]
        arguments = json.loads(call["function"]["arguments"] or "{}")
        result = get_weather(**arguments) if name == "get_weather" else "unknown tool"
        print(f"  ran {name}({arguments}) -> {result}")
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})

    second = await chat(client, key, {"model": model, "messages": messages, "tools": [WEATHER_TOOL]})
    print(f"turn 2 -> HTTP {second.status_code}, request {second.headers.get('x-mini-request-id', '?')[:12]}")
    if second.status_code != 200:
        print("  gateway said:", second.text[:300])
        return
    final = second.json()
    print("  final answer:", (final["choices"][0]["message"].get("content") or "")[:200])
    print("  usage:", final.get("usage"))


async def scenario_fault(client: httpx.AsyncClient, key: str) -> None:
    print("== fault handling ==")
    for attempt in range(1, 6):
        response = await chat(client, key, {"model": "chat-broken", "messages": [{"role": "user", "content": "hi"}]})
        code = response.json().get("error", {}).get("code", "ok")
        print(f"  attempt {attempt}: HTTP {response.status_code} {code}")


async def scenario_budget(client: httpx.AsyncClient, key: str, model: str) -> None:
    print("== budget ==")
    for attempt in range(1, 8):
        response = await chat(
            client, key, {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}
        )
        if response.status_code == 200:
            print(f"  attempt {attempt}: 200 (billable)")
            continue
        print(f"  attempt {attempt}: HTTP {response.status_code} {response.json().get('error', {}).get('code')}")
        break


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=["tools", "fault", "budget", "all"], default="all")
    parser.add_argument("--model", default="chat-fast")
    args = parser.parse_args()

    key = os.environ.get("PROD_KEY")
    if not key:
        raise SystemExit("set PROD_KEY to a virtual key from scripts/seed.py")

    async with httpx.AsyncClient(timeout=120) as client:
        if args.scenario in ("tools", "all"):
            await scenario_tools(client, key, args.model)
        if args.scenario in ("fault", "all"):
            await scenario_fault(client, key)
        if args.scenario in ("budget", "all"):
            await scenario_budget(client, key, "chat-mock")


if __name__ == "__main__":
    asyncio.run(main())
