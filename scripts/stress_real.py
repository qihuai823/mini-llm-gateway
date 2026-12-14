"""Bounded real-upstream stress: concurrency ladder against an actual vendor, not the mock.

It answers "does the gateway hold up under concurrent real traffic" — not "how fast is the vendor".
Kept short and small on purpose: vendor RPM/TPM limits and cost are the binding constraints, and a
run that trips the vendor's own limiter measures the limiter, not the gateway.

    python scripts/stress_real.py --model chat-qwen-direct --concurrency 20 --duration 120

The invariant it checks is the one that matters for a gateway: every request that returned 200 has
exactly one ledger row, and the ledger's own token totals match what the vendor reported.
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


def key_for(name: str) -> str:
    keys = json.loads((ROOT / ".dev-keys.json").read_text(encoding="utf-8"))
    return keys[name]


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((q / 100) * (len(ordered) - 1))))
    return ordered[index]


async def worker(
    client: httpx.AsyncClient,
    url: str,
    key: str,
    model: str,
    max_tokens: int,
    deadline: float,
    out: dict[str, Any],
) -> None:
    while time.monotonic() < deadline:
        started = time.perf_counter()
        try:
            response = await client.post(
                f"{url}/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "messages": [{"role": "user", "content": "说一个字"}], "max_tokens": max_tokens},
            )
        except Exception as exc:  # noqa: BLE001
            out["transport_errors"].append(str(exc)[:120])
            continue

        elapsed_ms = (time.perf_counter() - started) * 1000
        out["statuses"][str(response.status_code)] = out["statuses"].get(str(response.status_code), 0) + 1
        if response.status_code == 200:
            out["latencies"].append(elapsed_ms)
            rid = response.headers.get("x-mini-request-id", "")
            if rid:
                out["request_ids"].append(rid)
            usage = response.json().get("usage") or {}
            out["vendor_input"] += int(usage.get("prompt_tokens") or 0)
            out["vendor_output"] += int(usage.get("completion_tokens") or 0)
        elif response.status_code == 429:
            out["rate_limited"] += 1


async def ledger_check(request_ids: list[str]) -> dict[str, Any]:
    if not request_ids:
        return {"rows": 0, "missing": 0, "input": 0, "output": 0, "cost_micros": 0, "currency": None}
    async with get_sessionmaker(get_settings())() as session:
        rows = (
            await session.execute(
                text(
                    "select request_id, input_tokens, output_tokens, cost_micros, currency, latency_ms"
                    " from spend_logs where replace(request_id::text, '-', '') = any(:ids)"
                ),
                {"ids": [rid.replace("-", "") for rid in request_ids]},
            )
        ).all()
    ids_found = {str(row.request_id).replace("-", "") for row in rows}
    missing = sum(1 for rid in request_ids if rid.replace("-", "") not in ids_found)
    return {
        "rows": len(rows),
        "missing": missing,
        "input": sum(int(row.input_tokens) for row in rows),
        "output": sum(int(row.output_tokens) for row in rows),
        "cost_micros": sum(int(row.cost_micros) for row in rows),
        "currency": rows[0].currency if rows else None,
        "latency_p50": pct([float(row.latency_ms or 0) for row in rows], 50),
        "latency_p95": pct([float(row.latency_ms or 0) for row in rows], 95),
        "latency_p99": pct([float(row.latency_ms or 0) for row in rows], 99),
    }


async def run_once(args: argparse.Namespace) -> dict[str, Any]:
    key = key_for(args.key_name)
    out: dict[str, Any] = {
        "statuses": {},
        "latencies": [],
        "request_ids": [],
        "transport_errors": [],
        "rate_limited": 0,
        "vendor_input": 0,
        "vendor_output": 0,
    }
    limits = httpx.Limits(max_connections=args.concurrency * 2, max_keepalive_connections=args.concurrency * 2)
    async with httpx.AsyncClient(timeout=args.timeout_s, limits=limits) as client:
        started = time.monotonic()
        deadline = started + args.duration
        await asyncio.gather(
            *(
                worker(client, args.url, key, args.model, args.max_tokens, deadline, out)
                for _ in range(args.concurrency)
            )
        )
        wall = time.monotonic() - started

    ledger = await ledger_check(out["request_ids"])
    ok = int(out["statuses"].get("200", 0))
    return {
        "model": args.model,
        "concurrency": args.concurrency,
        "duration_s": round(wall, 1),
        "requests": ok,
        "rps": round(ok / wall, 2) if wall else 0,
        "statuses": out["statuses"],
        "transport_errors": len(out["transport_errors"]),
        "client_p50_ms": round(pct(out["latencies"], 50), 1),
        "client_p95_ms": round(pct(out["latencies"], 95), 1),
        "client_p99_ms": round(pct(out["latencies"], 99), 1),
        "gateway_p50_ms": round(ledger["latency_p50"], 1),
        "gateway_p95_ms": round(ledger["latency_p95"], 1),
        "gateway_p99_ms": round(ledger["latency_p99"], 1),
        "ledger_rows": ledger["rows"],
        "ledger_missing": ledger["missing"],
        "vendor_input_tokens": out["vendor_input"],
        "ledger_input_tokens": ledger["input"],
        "vendor_output_tokens": out["vendor_output"],
        "ledger_output_tokens": ledger["output"],
        "cost_micros": ledger["cost_micros"],
        "currency": ledger["currency"],
        "stdev_ms": round(statistics.pstdev(out["latencies"]), 1) if len(out["latencies"]) > 1 else 0.0,
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8081")
    parser.add_argument("--key-name", default="demo-user")
    parser.add_argument("--model", default="chat-qwen-direct")
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--duration", type=int, default=120)
    parser.add_argument("--max-tokens", type=int, default=16)
    parser.add_argument("--timeout-s", type=float, default=120.0)
    parser.add_argument("--ladder", default="", help="comma separated concurrency levels")
    parser.add_argument("--out", default="docs/EVAL_RESULTS_STRESS.json")
    args = parser.parse_args()

    levels = [int(part) for part in args.ladder.split(",") if part.strip()] or [args.concurrency]
    results = []
    for level in levels:
        args.concurrency = level
        print(f"== c={level} model={args.model} duration={args.duration}s ==")
        summary = await run_once(args)
        results.append(summary)
        print(
            f"  ok={summary['requests']} rps={summary['rps']} statuses={summary['statuses']} "
            f"client p50/p95/p99={summary['client_p50_ms']}/{summary['client_p95_ms']}/{summary['client_p99_ms']}ms "
            f"gateway p50={summary['gateway_p50_ms']}ms"
        )
        print(
            f"  ledger rows={summary['ledger_rows']} missing={summary['ledger_missing']} "
            f"tokens vendor={summary['vendor_input_tokens']}/{summary['vendor_output_tokens']} "
            f"ledger={summary['ledger_input_tokens']}/{summary['ledger_output_tokens']} "
            f"cost={summary['cost_micros']} {summary['currency']}"
        )

    out_path = ROOT / args.out
    out_path.write_text(
        json.dumps({"ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "results": results}, indent=2),
        encoding="utf-8",
    )
    print(f"\nwritten {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
