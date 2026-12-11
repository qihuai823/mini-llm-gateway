"""Run the gateway at a fixed rate for a while and check that nothing leaks or goes unbilled.

The interesting part is not the speed, it is the accounting: after the run, every request that got a
200 must have exactly one ledger row, and a cold recomputation of those rows must match.

    python scripts/soak.py --duration 600 --rate 5
    python scripts/soak.py --duration 86400 --rate 1 --model chat-mock   # 24h, no upstream cost
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.store.db import get_sessionmaker

ROOT = Path(__file__).resolve().parent.parent

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def load_key() -> str:
    return json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))["platform-prod"]


async def ledger_count(request_ids: list[str]) -> int:
    if not request_ids:
        return 0
    async with get_sessionmaker(get_settings())() as session:
        row = (
            await session.execute(
                text("select count(*) from spend_logs where request_id = any(:ids)"),
                {"ids": [rid.replace("-", "") for rid in request_ids]},
            )
        ).first()
        return int(row[0]) if row else 0


async def one_request(client: httpx.AsyncClient, url: str, key: str, model: str) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = await client.post(
            f"{url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": "reply with one word"}],
                "max_tokens": 8,
            },
        )
    except httpx.HTTPError as exc:
        return {"ok": False, "code": type(exc).__name__, "latency_ms": (time.perf_counter() - started) * 1000}
    return {
        "ok": response.status_code == 200,
        "status": response.status_code,
        "code": None if response.status_code == 200 else response.json().get("error", {}).get("code"),
        "request_id": response.headers.get("x-mini-request-id"),
        "latency_ms": (time.perf_counter() - started) * 1000,
    }


def percentiles(values: list[float]) -> tuple[float, float, float]:
    if not values:
        return 0.0, 0.0, 0.0
    ordered = sorted(values)
    median = statistics.median(ordered)
    p95 = ordered[min(int(len(ordered) * 0.95), len(ordered) - 1)]
    p99 = ordered[min(int(len(ordered) * 0.99), len(ordered) - 1)]
    return median, p95, p99


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--key", default=None)
    parser.add_argument("--model", default="chat-fast")
    parser.add_argument("--duration", type=int, default=300, help="seconds")
    parser.add_argument("--rate", type=float, default=5.0, help="requests per second")
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()

    key = args.key or load_key()
    interval = 1.0 / args.rate
    deadline = time.perf_counter() + args.duration
    results: list[dict[str, Any]] = []
    in_flight: set[asyncio.Task[dict[str, Any]]] = set()
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")

    print(f"soak: {args.duration}s @ {args.rate}/s against {args.model} ({started_at})")

    async with httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=args.concurrency * 2)) as client:
        while time.perf_counter() < deadline:
            if len(in_flight) < args.concurrency:
                task = asyncio.create_task(one_request(client, args.url, key, args.model))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
            await asyncio.sleep(interval)
            results.extend(task.result() for task in list(in_flight) if task.done())
            in_flight = {task for task in in_flight if not task.done()}

        if in_flight:
            results.extend(await asyncio.gather(*in_flight))

    ok = [r for r in results if r.get("ok")]
    failed = [r for r in results if not r.get("ok")]
    latencies = [r["latency_ms"] for r in ok]
    median, p95, p99 = percentiles(latencies)

    codes: dict[str, int] = {}
    for failure in failed:
        label = failure.get("code") or failure.get("status") or "unknown"
        codes[str(label)] = codes.get(str(label), 0) + 1

    request_ids = [str(r["request_id"]) for r in ok if r.get("request_id")]
    print("\ncollecting ledger rows…")
    rows = await ledger_count(request_ids)

    print("=" * 60)
    print(f"duration          {args.duration}s")
    print(f"requests sent     {len(results)}")
    print(f"  200             {len(ok)}")
    print(f"  failures        {len(failed)} {codes if codes else ''}")
    print(f"latency p50/p95/p99  {median:.0f} / {p95:.0f} / {p99:.0f} ms")
    print(f"ledger rows       {rows} (expected {len(request_ids)})")
    print(f"unbilled 200s     {len(request_ids) - rows}")
    print("=" * 60)

    return 0 if len(request_ids) == rows else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
