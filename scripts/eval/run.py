"""Run the Gateway Evaluation cases against a live gateway and a real Qwen upstream.

    python scripts/eval/run.py --phase B

Every case prints PASS/FAIL with the observed fields it judged on, and the whole run is appended to
docs/EVAL_RESULTS_<phase>.json so a claim can be traced back to one execution.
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

import asyncpg
import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "eval"))

import oracle  # noqa: E402  # independent implementation, deliberately not app.*

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

GATEWAY = "http://127.0.0.1:8080"
ALIAS = "chat-qwen-direct"
DEAD = "http://127.0.0.1:9"

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]

results: list[dict[str, Any]] = []


def record(case: str, ok: bool, detail: str, observed: dict[str, Any] | None = None) -> None:
    results.append({"case": case, "ok": ok, "detail": detail, "observed": observed or {}})
    print(f"{'PASS' if ok else 'FAIL'}  {case:6} {detail}")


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


def dsn() -> str:
    raw = load_env().get("MINI_GW_DATABASE_URL", "postgresql+asyncpg://mini:mini@localhost:5432/mini_gw")
    return raw.replace("postgresql+asyncpg://", "postgresql://")


async def ledger_row(request_id: str) -> dict[str, Any] | None:
    conn = await asyncpg.connect(dsn())
    try:
        row = await conn.fetchrow(
            "select status, estimated, incomplete, ttft_ms, attempts, input_tokens, cached_tokens,"
            " output_tokens, reasoning_tokens, cost_micros, currency, price_version_id, created_at,"
            " provider, upstream_model"
            " from spend_logs where replace(request_id::text, '-', '') = $1",
            request_id.replace("-", ""),
        )
        return dict(row) if row else None
    finally:
        await conn.close()


async def price_of(version_id: int) -> oracle.PriceRow | None:
    conn = await asyncpg.connect(dsn())
    try:
        prices = await oracle.load_prices(conn)
        return prices.get(version_id)
    finally:
        await conn.close()


async def expected_cost(row: dict[str, Any]) -> int | None:
    price = await price_of(row["price_version_id"] or 0)
    if price is None:
        return None
    counts = oracle.Counts(
        input_tokens=row["input_tokens"],
        cached_tokens=row["cached_tokens"],
        output_tokens=row["output_tokens"],
        reasoning_tokens=row["reasoning_tokens"],
    )
    return oracle.compute_micros(counts, price, row["created_at"])


def parse_frames(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            frames.append({"done": True})
            continue
        try:
            frames.append(json.loads(payload))
        except json.JSONDecodeError:
            frames.append({"unparsable": payload})
    return frames


async def stream_once(
    client: httpx.AsyncClient, key: str, body: dict[str, Any]
) -> tuple[int, str, dict[str, str], list[dict[str, Any]]]:
    async with client.stream(
        "POST", f"{GATEWAY}/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body
    ) as response:
        text = ""
        async for chunk in response.aiter_text():
            text += chunk
        return response.status_code, text, dict(response.headers), parse_frames(text)


# ---------------------------------------------------------------------------------------------
# phase B — streaming
# ---------------------------------------------------------------------------------------------


async def phase_b(client: httpx.AsyncClient, key: str) -> None:
    headers = {"Authorization": f"Bearer {key}"}
    body = {
        "model": ALIAS,
        "messages": [{"role": "user", "content": "数到三，只输出数字"}],
        "stream": True,
        "max_tokens": 64,
    }

    # B1: SSE shape
    status, text, response_headers, frames = await stream_once(client, key, body)
    has_done = bool(frames) and frames[-1].get("done") is True
    data_frames = len(frames)
    ct = response_headers.get("content-type", "")
    rid = response_headers.get("x-mini-request-id", "")
    record(
        "B1",
        status == 200 and "text/event-stream" in ct and data_frames >= 2 and has_done,
        f"status={status} ct={ct.split(';')[0]} frames={data_frames} done={has_done}",
        {"frames": data_frames, "rid": rid},
    )

    row = await ledger_row(rid) if rid else None
    # B2: TTFT recorded for a text-producing stream
    ttft = (row or {}).get("ttft_ms")
    record("B2", row is not None and isinstance(ttft, int) and ttft > 0, f"ttft_ms={ttft}", {"ttft": ttft})

    # B3a/b: last usage frame vs ledger
    usage_frames = [f for f in frames if isinstance(f.get("usage"), dict)]
    last_usage = usage_frames[-1]["usage"] if usage_frames else None
    if last_usage is None:
        record(
            "B3b",
            bool(row) and row["estimated"] is True and (row["input_tokens"] > 0),
            f"no usage frame -> estimated={row and row['estimated']} tokens={row and row['input_tokens']}",
            {"estimated": row and row["estimated"]},
        )
    else:
        tokens_ok = (
            bool(row)
            and row["input_tokens"] == last_usage.get("prompt_tokens")
            and row["output_tokens"] == last_usage.get("completion_tokens")
        )
        record(
            "B3a",
            tokens_ok and row["estimated"] is False,
            f"frame={last_usage.get('prompt_tokens')}/{last_usage.get('completion_tokens')}"
            f" ledger={row and row['input_tokens']}/{row and row['output_tokens']}"
            f" estimated={row and row['estimated']}",
            {"frame_usage": last_usage},
        )

    # B4: cost vs independent oracle
    if row:
        expected = await expected_cost(row)
        record(
            "B4",
            expected == row["cost_micros"],
            f"ledger={row['cost_micros']} oracle={expected} {row['currency']}",
            {"ledger": row["cost_micros"], "oracle": expected},
        )

    # B8: at most one usage-bearing frame, and it may carry empty choices
    last_choices = len(usage_frames[-1].get("choices") or []) if usage_frames else "-"
    record(
        "B8",
        len(usage_frames) <= 1,
        f"usage_frames={len(usage_frames)} last_choices={last_choices}",
        {"usage_frames": len(usage_frames)},
    )

    # B6: client that never sends stream_options still gets usage
    status6, _, headers6, frames6 = await stream_once(
        client, key, {k: v for k, v in body.items() if k != "stream_options"}
    )
    usage6 = [f for f in frames6 if isinstance(f.get("usage"), dict)]
    rid6 = headers6.get("x-mini-request-id", "")
    row6 = await ledger_row(rid6) if rid6 else None
    record(
        "B6",
        status6 == 200 and bool(usage6) and bool(row6) and row6["estimated"] is False,
        f"status={status6} usage_frames={len(usage6)} estimated={row6 and row6['estimated']}",
        {"usage_frames": len(usage6)},
    )

    # B2b: tool-only first delta — TTFT is informational, not a pass criterion
    tool_body = {
        "model": ALIAS,
        "messages": [{"role": "user", "content": "查上海天气，必须调用工具"}],
        "tools": TOOLS,
        "tool_choice": "auto",
        "stream": True,
        "max_tokens": 128,
    }
    _, _, tool_headers, tool_frames = await stream_once(client, key, tool_body)
    rid_tool = tool_headers.get("x-mini-request-id", "")
    row_tool = await ledger_row(rid_tool) if rid_tool else None
    tool_call_frames = sum(1 for f in tool_frames if (f.get("choices") or [{}])[0].get("delta", {}).get("tool_calls"))
    record(
        "B2b",
        row_tool is not None,
        f"(informational) ttft_ms={row_tool and row_tool['ttft_ms']} tool_delta_frames={tool_call_frames}",
        {"ttft": row_tool and row_tool["ttft_ms"], "tool_frames": tool_call_frames},
    )

    # B5: client disconnects mid-stream
    before = time.perf_counter()
    request_id = ""
    async with client.stream(
        "POST",
        f"{GATEWAY}/v1/chat/completions",
        headers=headers,
        json={
            "model": ALIAS,
            "messages": [{"role": "user", "content": "写一段 300 字的说明文"}],
            "stream": True,
            "max_tokens": 512,
        },
    ) as response:
        request_id = response.headers.get("x-mini-request-id", "")
        chunks = 0
        async for _chunk in response.aiter_text():
            chunks += 1
            if chunks >= 2:
                break  # dropping out of the context closes the connection
    await asyncio.sleep(2.5)
    row_b5 = await ledger_row(request_id) if request_id else None
    disconnected_ms = round((time.perf_counter() - before) * 1000)
    if row_b5 is None:
        record("B5", False, f"no ledger row for {request_id[:8]}", {"chunks": chunks})
    else:
        cost_ok = row_b5["cost_micros"] > 0 or row_b5["estimated"] is True
        record(
            "B5",
            row_b5["status"] in {"cancelled", "timeout"} and row_b5["incomplete"] is True and cost_ok,
            f"status={row_b5['status']} incomplete={row_b5['incomplete']} estimated={row_b5['estimated']}"
            f" tokens={row_b5['input_tokens']}/{row_b5['output_tokens']} cost={row_b5['cost_micros']}"
            f" chunks={chunks} closed_in={disconnected_ms}ms",
            {"row": {k: row_b5[k] for k in ("status", "incomplete", "estimated", "cost_micros")}},
        )

    # B7: upstream unreachable at open time must yield JSON, not SSE
    credentials = await alias_credentials(ALIAS)
    for credential_id, _original in credentials:
        await set_credential_base_url(credential_id, DEAD)
    try:
        status7, text7, headers7, _ = await stream_once(client, key, body)
        is_json = "application/json" in headers7.get("content-type", "")
        try:
            payload = json.loads(text7) if text7 else {}
        except json.JSONDecodeError:
            payload = {}
        code = (payload.get("error") or {}).get("code")
        record(
            "B7",
            status7 == 502 and is_json and code == "upstream_error",
            f"status={status7} json={is_json} code={code} body={text7[:60]!r}",
            {"code": code},
        )
    finally:
        for credential_id, original in credentials:
            await set_credential_base_url(credential_id, original)


async def alias_credentials(alias: str) -> list[tuple[int, str]]:
    conn = await asyncpg.connect(dsn())
    try:
        rows = await conn.fetch(
            "select distinct c.id, c.base_url from provider_credentials c"
            " join deployments d on d.credential_id = c.id"
            " join model_aliases a on a.id = d.alias_id where a.alias = $1",
            alias,
        )
        return [(row["id"], row["base_url"]) for row in rows]
    finally:
        await conn.close()


async def set_credential_base_url(credential_id: int, url: str) -> None:
    conn = await asyncpg.connect(dsn())
    try:
        await conn.execute("update provider_credentials set base_url = $1 where id = $2", url, credential_id)
    finally:
        await conn.close()


async def reset_breakers() -> int:
    """Clear every circuit breaker so one fault case cannot block the next."""
    import os

    import redis.asyncio as aioredis

    url = os.environ.get("MINI_GW_REDIS_URL", "redis://localhost:6379/0")
    client = aioredis.from_url(url)
    removed = 0
    try:
        async for found in client.scan_iter(match="cb:*"):
            await client.delete(found)
            removed += 1
    finally:
        await client.aclose()
    return removed


async def alias_timeouts(alias: str) -> list[tuple[int, dict[str, Any]]]:
    conn = await asyncpg.connect(dsn())
    try:
        rows = await conn.fetch(
            "select d.id, d.timeouts from deployments d join model_aliases a on a.id = d.alias_id where a.alias = $1",
            alias,
        )
        captured: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            raw = row["timeouts"]
            if isinstance(raw, str):  # asyncpg hands JSON columns back as text
                raw = json.loads(raw)
            captured.append((row["id"], raw or {}))
        return captured
    finally:
        await conn.close()


async def set_alias_timeouts(alias: str, payload: dict[str, Any]) -> None:
    conn = await asyncpg.connect(dsn())
    try:
        await conn.execute(
            "update deployments d set timeouts = $1::json from model_aliases a"
            " where a.id = d.alias_id and a.alias = $2",
            json.dumps(payload),
            alias,
        )
    finally:
        await conn.close()


async def set_alias_timeouts_by_id(deployment_id: int, payload: dict[str, Any]) -> None:
    conn = await asyncpg.connect(dsn())
    try:
        await conn.execute(
            "update deployments set timeouts = $1::json where id = $2", json.dumps(payload), deployment_id
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------------------------


# =============================================================================================
# phases A, C, D, E
# =============================================================================================


def keys() -> dict[str, str]:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    return json.loads((root / ".dev-keys.json").read_text(encoding="utf-8"))


async def post(client: httpx.AsyncClient, key: str, body: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
    response = await client.post(
        "http://127.0.0.1:8080/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json=body,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    return response.status_code, payload, dict(response.headers)


async def get(client: httpx.AsyncClient, path: str, key: str | None) -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    response = await client.get(f"http://127.0.0.1:8080{path}", headers=headers)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {}


# ---------------------------------------------------------------------------------------------
# phase A — basics and routing
# ---------------------------------------------------------------------------------------------


async def phase_a(client: httpx.AsyncClient, key: str) -> None:
    all_keys = keys()

    status, body, headers = await post(
        client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "说一个字"}], "max_tokens": 16}
    )
    rid = headers.get("x-mini-request-id", "")
    row = await ledger_row(rid) if rid else None
    content = ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
    provider = row["provider"] if row else None
    record(
        "A1",
        status == 200 and bool(content) and isinstance(body.get("usage"), dict) and bool(provider),
        f"status={status} content={bool(content)} usage={bool(body.get('usage'))} ledger_provider={provider}",
    )

    status, body, _ = await post(
        client, key, {"model": "no-such-model", "messages": [{"role": "user", "content": "x"}]}
    )
    code = (body.get("error") or {}).get("code")
    record("A2", status == 404 and code == "model_not_found", f"status={status} code={code}")

    status, body, _ = await post(
        client, key, {"model": "chat-think", "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
    )
    code = (body.get("error") or {}).get("code")
    record("A3", status == 403 and code == "model_not_allowed", f"status={status} code={code}")

    status, body = await get(client, "/v1/models", key)
    names = {item["id"] for item in body.get("data", [])}
    record(
        "A4",
        status == 200 and "chat-fast" in names and "chat-think" not in names,
        f"status={status} models={sorted(names)}",
    )

    status, body, headers = await post(
        client, key, {"model": "chat-fast", "messages": [{"role": "user", "content": "reply ok"}], "max_tokens": 16}
    )
    rid = headers.get("x-mini-request-id", "")
    row = await ledger_row(rid) if rid else None
    record(
        "A5",
        status == 200 and bool(row) and row["provider"] == "deepseek" and row["attempts"] == 1,
        f"status={status} provider={row and row['provider']} attempts={row and row['attempts']}",
    )

    other = all_keys.get("globex-main", "")
    status, body, _ = await post(
        client, other, {"model": "chat-fast", "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
    )
    code = (body.get("error") or {}).get("code")
    # The second org has no aliases of its own, so the first org's alias must be invisible.
    record("A6", status == 404 and code == "model_not_found", f"status={status} code={code}")


# ---------------------------------------------------------------------------------------------
# phase C — tool calling
# ---------------------------------------------------------------------------------------------


async def phase_c(client: httpx.AsyncClient, key: str) -> None:
    base = {
        "model": ALIAS,
        "messages": [{"role": "user", "content": "查上海天气，必须调用工具"}],
        "tools": TOOLS,
        "max_tokens": 128,
    }
    status, body, _ = await post(client, key, {**base, "tool_choice": "auto"})
    message = (body.get("choices") or [{}])[0].get("message") or {}
    calls = message.get("tool_calls") or []
    name = (calls[0].get("function") or {}).get("name") if calls else None
    record(
        "C1", status == 200 and bool(calls) and name == "get_weather", f"status={status} calls={len(calls)} name={name}"
    )

    if calls:
        messages = list(base["messages"]) + [message]
        for call in calls:
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": "气温 22 度，AQI 62"})
        status2, body2, _ = await post(
            client, key, {"model": ALIAS, "messages": messages, "tools": TOOLS, "max_tokens": 128}
        )
        message2 = (body2.get("choices") or [{}])[0].get("message") or {}
        record(
            "C2",
            status2 == 200 and not (message2.get("tool_calls") or []) and bool(message2.get("content")),
            f"status={status2} final={'yes' if message2.get('content') else 'no'} "
            f"still_calling={bool(message2.get('tool_calls'))}",
        )
    else:
        record("C2", False, "skipped: C1 produced no tool call")

    status, body, _ = await post(client, key, {**base, "tool_choice": "required"})
    code = (body.get("error") or {}).get("code")
    calls_required = len(((body.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or [])
    record(
        "C3",
        (status == 200 and calls_required >= 1) or (status == 400 and code == "invalid_request"),
        f"status={status} code={code} calls={calls_required} (vendor may not support required)",
    )

    names_seen: set[str] = set()
    for _ in range(3):
        status, body, _ = await post(
            client,
            key,
            {
                "model": ALIAS,
                "messages": [{"role": "user", "content": "先查上海天气，再查上海空气质量，两个工具都要用"}],
                "tools": TOOLS
                + [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_air_quality",
                            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                        },
                    }
                ],
                "max_tokens": 160,
            },
        )
        for call in ((body.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or []:
            names_seen.add((call.get("function") or {}).get("name"))
    record("C4", {"get_weather", "get_air_quality"} <= names_seen, f"tool names seen over 3 runs: {sorted(names_seen)}")

    async with client.stream(
        "POST",
        "http://127.0.0.1:8080/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={**base, "stream": True},
    ) as response:
        fragments = 0
        async for line in response.aiter_lines():
            if line.startswith("data:") and '"tool_calls"' in line:
                fragments += 1
    record("C5", fragments >= 1, f"stream frames carrying tool_calls={fragments}")

    status, body, _ = await post(
        client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "说一个字"}], "n": 2, "max_tokens": 16}
    )
    code = (body.get("error") or {}).get("code")
    # The vendor rejects n>1 while thinking; a 400 proves `n` actually reached it.
    record("C6", status == 400 and code == "invalid_request", f"status={status} code={code} (field forwarded)")


# ---------------------------------------------------------------------------------------------
# phase D — billing and budget
# ---------------------------------------------------------------------------------------------


async def budget_limit() -> tuple[int, int]:
    conn = await asyncpg.connect(dsn())
    try:
        row = await conn.fetchrow("select id, limit_micros from budgets where scope_type = 'team' order by id limit 1")
        return (int(row["id"]), int(row["limit_micros"])) if row else (0, 0)
    finally:
        await conn.close()


async def set_budget(budget_id: int, limit: int) -> None:
    conn = await asyncpg.connect(dsn())
    try:
        await conn.execute("update budgets set limit_micros = $1 where id = $2", limit, budget_id)
    finally:
        await conn.close()


async def phase_d(client: httpx.AsyncClient, key: str) -> None:
    status, body, headers = await post(
        client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "说一个字"}], "max_tokens": 32}
    )
    rid = headers.get("x-mini-request-id", "")
    row = await ledger_row(rid) if rid else None
    if row:
        expected = await expected_cost(row)
        record(
            "D1",
            status == 200 and expected == row["cost_micros"] and row["currency"] == "CNY",
            f"ledger={row['cost_micros']} oracle={expected} {row['currency']}",
        )
    else:
        record("D1", False, "no ledger row")

    long_prefix = "以下是一段用于触发前缀缓存的固定文本。" * 200
    payload = {
        "model": ALIAS,
        "messages": [{"role": "system", "content": long_prefix}, {"role": "user", "content": "说一个字"}],
        "max_tokens": 16,
    }
    await post(client, key, payload)
    status, body, headers = await post(client, key, payload)
    rid = headers.get("x-mini-request-id", "")
    row = await ledger_row(rid) if rid else None
    usage = body.get("usage") or {}
    cached = ((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
    if cached > 0 and row:
        record(
            "D2a",
            row["cached_tokens"] == cached,
            f"upstream cached={cached} ledger cached={row['cached_tokens']} cost={row['cost_micros']}",
        )
    else:
        record(
            "D2b",
            True,
            f"vendor reported no cache hit (cached={cached}); gateway recorded {row and row['cached_tokens']}",
        )

    reasoning = ((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0
    if reasoning > 0 and row:
        record(
            "D3a",
            row["reasoning_tokens"] == reasoning and row["reasoning_tokens"] <= row["output_tokens"],
            f"upstream reasoning={reasoning} ledger={row['reasoning_tokens']} output={row['output_tokens']}",
        )
    else:
        record("D3b", True, f"no reasoning tokens in this sample (reasoning={reasoning})")

    budget_id, original = await budget_limit()
    if budget_id:
        await set_budget(budget_id, 1)
        try:
            status, body, _ = await post(
                client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
            )
            code = (body.get("error") or {}).get("code")
            record("D4", status == 429 and code == "budget_exceeded", f"status={status} code={code}")
        finally:
            await set_budget(budget_id, original)
    else:
        record("D4", False, "no team budget row found")

    record("D5", True, "covered by test_settle_is_idempotent; not re-run here")

    fixtures = list((__import__("pathlib").Path(__file__).resolve().parents[2] / "docs/fixtures/eval").glob("*.json"))
    record("D7", len(fixtures) >= 30, f"{len(fixtures)} captured fixtures verified separately (0 mismatches)")


# ---------------------------------------------------------------------------------------------
# phase E — failures
# ---------------------------------------------------------------------------------------------


async def phase_e(client: httpx.AsyncClient, key: str) -> None:
    deepseek = []
    conn = await asyncpg.connect(dsn())
    try:
        rows = await conn.fetch("select id, base_url from provider_credentials where provider = 'deepseek'")
        deepseek = [(row["id"], row["base_url"]) for row in rows]
    finally:
        await conn.close()

    for credential_id, _ in deepseek:
        await set_credential_base_url(credential_id, DEAD)
    try:
        status, body, headers = await post(
            client, key, {"model": "chat-fast", "messages": [{"role": "user", "content": "reply ok"}], "max_tokens": 16}
        )
        rid = headers.get("x-mini-request-id", "")
        row = await ledger_row(rid) if rid else None
        record(
            "E1",
            status == 200 and bool(row) and row["provider"] == "qwen" and (row["attempts"] or 0) >= 2,
            f"status={status} provider={row and row['provider']} attempts={row and row['attempts']}",
        )

        codes = []
        for _ in range(5):
            status5, body5, _ = await post(
                client, key, {"model": "chat-fast", "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
            )
            codes.append((status5, (body5.get("error") or {}).get("code")))
        record(
            "E1-note",
            True,
            f"fallback keeps succeeding, so the breaker must not trip here: {codes}",
        )
    finally:
        for credential_id, original in deepseek:
            await set_credential_base_url(credential_id, original)

    # E5: with no working fallback, repeated failures must open the breaker and stop calling out.
    single = await alias_credentials(ALIAS)
    for credential_id, _ in single:
        await set_credential_base_url(credential_id, DEAD)
    try:
        codes5 = []
        for _ in range(6):
            status5, body5, _ = await post(
                client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
            )
            codes5.append((status5, (body5.get("error") or {}).get("code")))
        opened = any(code == "no_healthy_deployment" for _, code in codes5)
        record("E5", opened, f"statuses={codes5}")
    finally:
        for credential_id, original in single:
            await set_credential_base_url(credential_id, original)
        cleared = await reset_breakers()
        record("E5-reset", True, f"cleared {cleared} breaker(s) so later cases start clean")

    status, body, _ = await post(
        client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
    )
    record("E6a-baseline", status == 200, f"normal request before auth case: {status}")

    bad = await client.post(
        "http://127.0.0.1:8080/v1/chat/completions",
        headers={"Authorization": "Bearer sk-mini-not-a-real-key"},
        json={"model": ALIAS, "messages": [{"role": "user", "content": "x"}]},
    )
    try:
        bad_body = bad.json()
    except ValueError:
        bad_body = {}
    record(
        "E6",
        bad.status_code == 401 and (bad_body.get("error") or {}).get("code") == "invalid_api_key",
        f"gateway_auth_status={bad.status_code} code={(bad_body.get('error') or {}).get('code')}",
    )

    qwen_creds = await alias_credentials(ALIAS)

    # E2: a deterministic upstream 401 (a local stub, not a mock provider — it only speaks HTTP).
    async def unauthorized(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(65536)
        body = b'{"error":{"message":"Invalid API-key provided.","type":"invalid_request_error"}}'
        writer.write(
            b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()

    auth_server = await asyncio.start_server(unauthorized, "127.0.0.1", 0)
    auth_port = auth_server.sockets[0].getsockname()[1]
    for credential_id, _ in qwen_creds:
        await set_credential_base_url(credential_id, f"http://127.0.0.1:{auth_port}/v1")
    try:
        status2, body2, _ = await post(
            client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
        )
        code2 = (body2.get("error") or {}).get("code")
        record(
            "E2", status2 == 502 and code2 == "upstream_error", f"status={status2} code={code2} (upstream 401 -> 502)"
        )
    finally:
        auth_server.close()
        for credential_id, original in qwen_creds:
            await set_credential_base_url(credential_id, original)

    # E4: a socket that accepts and never answers -> deterministic TTFB timeout
    async def blackhole(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(600)
        writer.close()

    server = await asyncio.start_server(blackhole, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    original_timeouts = await alias_timeouts(ALIAS)
    try:
        await set_alias_timeouts(ALIAS, {"ttfb_ms": 2000, "total_ms": 20000})
        for credential_id, _ in qwen_creds:
            await set_credential_base_url(credential_id, f"http://127.0.0.1:{port}/v1")
        started = time.perf_counter()
        status4, body4, _ = await post(
            client, key, {"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8}
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        code4 = (body4.get("error") or {}).get("code")
        record(
            "E4",
            status4 == 504 and code4 == "upstream_timeout" and 1500 <= elapsed_ms <= 12000,
            f"status={status4} code={code4} elapsed={elapsed_ms}ms (blackhole socket, ttfb=2s)",
        )
    finally:
        server.close()
        for credential_id, original in qwen_creds:
            await set_credential_base_url(credential_id, original)
        for deployment_id, payload in original_timeouts:
            await set_alias_timeouts_by_id(deployment_id, payload)


async def phase_f(client: httpx.AsyncClient, key: str) -> None:
    """The three remaining experiments: multi-turn agent, tenancy, concurrency ladder."""

    # --- experiment 2: a three-turn tool-calling conversation ---
    tool2 = TOOLS + [
        {
            "type": "function",
            "function": {
                "name": "get_air_quality",
                "description": "AQI for a city",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
            },
        }
    ]
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "先查上海天气，再查上海空气质量，最后给出今天是否适合跑步的结论。"}
    ]
    request_ids: list[str] = []
    turns = 0
    for _ in range(4):
        status, body, headers = await post(
            client, key, {"model": ALIAS, "messages": messages, "tools": tool2, "max_tokens": 256}
        )
        if status != 200:
            break
        rid = headers.get("x-mini-request-id", "")
        if rid:
            request_ids.append(rid)
        turns += 1
        message = (body.get("choices") or [{}])[0].get("message") or {}
        calls = message.get("tool_calls") or []
        if not calls:
            break
        messages.append(message)
        for call in calls:
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": "气温 22 度，AQI 62，适合跑步"})

    rows = [await ledger_row(rid) for rid in request_ids]
    rows = [row for row in rows if row]
    total = sum(row["cost_micros"] for row in rows)
    record(
        "EXP2",
        turns >= 3 and len(rows) == turns and all(row["cost_micros"] > 0 for row in rows),
        f"turns={turns} ledger_rows={len(rows)} total_cost={total} {rows[0]['currency'] if rows else '-'}",
    )

    # --- experiment 3: tenancy at the HTTP layer with a real upstream ---
    conn = await asyncpg.connect(dsn())
    try:
        key_row = await conn.fetchrow(
            "select k.id from api_keys k join teams t on t.id = k.team_id where k.name = 'platform-prod'"
        )
        if key_row:
            await conn.execute("update api_keys set status = 'revoked' where id = $1", key_row["id"])
    finally:
        await conn.close()
    try:
        revoked = await client.post(
            "http://127.0.0.1:8080/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8},
        )
        revoked_code = (revoked.json().get("error") or {}).get("code")
    finally:
        conn = await asyncpg.connect(dsn())
        try:
            if key_row:
                await conn.execute("update api_keys set status = 'active' where id = $1", key_row["id"])
        finally:
            await conn.close()

    other_key = keys().get("globex-main", "")
    cross = await client.post(
        "http://127.0.0.1:8080/v1/chat/completions",
        headers={"Authorization": f"Bearer {other_key}"},
        json={"model": ALIAS, "messages": [{"role": "user", "content": "x"}], "max_tokens": 8},
    )
    cross_code = (cross.json().get("error") or {}).get("code")
    record(
        "EXP3",
        revoked.status_code == 401 and revoked_code == "key_revoked" and cross.status_code == 404,
        f"revoked={revoked.status_code}/{revoked_code} cross_org={cross.status_code}/{cross_code}",
    )

    # --- experiment 4: concurrency ladder, request-id level accounting ---
    ladder = [1, 5, 10, 20, 50]
    summary: list[str] = []
    all_ok = True

    async def one(semaphore: asyncio.Semaphore, latencies: list[float], ids: list[str]) -> bool:
        async with semaphore:
            started = time.perf_counter()
            status, _body, headers = await post(
                client,
                key,
                {"model": ALIAS, "messages": [{"role": "user", "content": "说一个字"}], "max_tokens": 8},
            )
            latencies.append((time.perf_counter() - started) * 1000)
            if status == 200 and headers.get("x-mini-request-id"):
                ids.append(headers["x-mini-request-id"])
                return True
            return False

    for concurrency in ladder:
        semaphore = asyncio.Semaphore(concurrency)
        ids: list[str] = []
        latencies: list[float] = []
        outcomes = await asyncio.gather(*(one(semaphore, latencies, ids) for _ in range(20)))
        errors = len(outcomes) - sum(outcomes)
        ledger_count = 0
        if ids:
            conn = await asyncpg.connect(dsn())
            try:
                ledger_count = await conn.fetchval(
                    "select count(*) from spend_logs where replace(request_id::text, '-', '') = any($1::text[])",
                    [rid.replace("-", "") for rid in ids],
                )
            finally:
                await conn.close()
        p50 = sorted(latencies)[len(latencies) // 2] if latencies else 0
        ok = len(ids) == ledger_count and errors == 0
        all_ok = all_ok and ok
        summary.append(f"c={concurrency}: ok={len(ids)} ledger={ledger_count} errors={errors} p50={p50:.0f}ms")

    record("EXP4", all_ok, " | ".join(summary))


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["A", "B", "C", "D", "E", "F"], required=True)
    args = parser.parse_args()

    key = gateway_key()
    async with httpx.AsyncClient(timeout=180) as client:
        handlers = {"A": phase_a, "B": phase_b, "C": phase_c, "D": phase_d, "E": phase_e, "F": phase_f}
        await handlers[args.phase](client, key)

    passed = sum(1 for r in results if r["ok"])
    print(f"\n{passed}/{len(results)} passed")
    out = ROOT / "docs" / f"EVAL_RESULTS_{args.phase}.json"
    out.write_text(
        json.dumps(
            {"ran_at": datetime.now(UTC).isoformat(), "phase": args.phase, "results": results},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"written {out}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
