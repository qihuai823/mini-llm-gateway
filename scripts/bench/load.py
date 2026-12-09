"""Closed-loop load generator: N concurrent workers, keep-alive, latency percentiles."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from statistics import mean

import httpx

CHAT_BODY = {"model": "chat-mock", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--endpoint", choices=["health", "chat"], default="health")
    parser.add_argument("--key", default="")
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--warmup", type=float, default=2.0)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--model", default="chat-mock")
    return parser.parse_args()


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(len(ordered) * fraction), len(ordered) - 1)
    return ordered[index]


async def worker(
    client: httpx.AsyncClient,
    args: argparse.Namespace,
    stop_at: float,
    latencies: list[float],
    errors: list[int],
) -> None:
    headers = {"Authorization": f"Bearer {args.key}"} if args.key else {}
    body = dict(CHAT_BODY, model=args.model)
    while time.monotonic() < stop_at:
        started = time.perf_counter()
        try:
            if args.endpoint == "health":
                response = await client.get(f"{args.url}/health", headers=headers)
            else:
                response = await client.post(f"{args.url}/v1/chat/completions", headers=headers, json=body)
        except Exception:  # noqa: BLE001  # a failed request is a data point, not a crash
            errors[0] += 1
            continue
        elapsed_ms = (time.perf_counter() - started) * 1000
        if response.status_code >= 400:
            errors[0] += 1
            continue
        latencies.append(elapsed_ms)


async def run(args: argparse.Namespace) -> dict[str, object]:
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
    async with httpx.AsyncClient(limits=limits, timeout=60, http2=False) as client:
        await asyncio.gather(
            *[worker(client, args, time.monotonic() + args.warmup, [], [0]) for _ in range(args.concurrency)]
        )

        latencies: list[float] = []
        errors = [0]
        started = time.monotonic()
        stop_at = started + args.duration
        await asyncio.gather(*[worker(client, args, stop_at, latencies, errors) for _ in range(args.concurrency)])
        elapsed = time.monotonic() - started

    total = len(latencies) + errors[0]
    return {
        "endpoint": args.endpoint,
        "concurrency": args.concurrency,
        "duration_s": round(elapsed, 2),
        "requests": total,
        "errors": errors[0],
        "rps": round(total / elapsed, 1) if elapsed else 0,
        "p50_ms": round(percentile(latencies, 0.50), 2),
        "p95_ms": round(percentile(latencies, 0.95), 2),
        "p99_ms": round(percentile(latencies, 0.99), 2),
        "mean_ms": round(mean(latencies), 2) if latencies else 0,
        "max_ms": round(max(latencies), 2) if latencies else 0,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run(parse_args())), ensure_ascii=False))
