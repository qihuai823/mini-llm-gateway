"""Measure what the gateway costs when the upstream is a real vendor.

A throughput number against a real API mostly measures the vendor's queue, not the gateway. The
useful measurement is the difference between calling the vendor directly and calling it through
the gateway with an identical payload — that difference is the gateway's own overhead.

    python scripts/bench/overhead.py --provider qwen --samples 20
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

ROOT = Path(__file__).resolve().parents[2]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROVIDERS: dict[str, dict[str, str]] = {
    "qwen": {"env_key": "QWEN_API_KEY", "env_url": "QWEN_BASE_URL", "model": "qwen3.8-flash"},
    "deepseek": {"env_key": "DEEPSEEK_API_KEY_PRIMARY", "env_url": "DEEPSEEK_BASE_URL", "model": "deepseek-flash"},
}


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


def percentiles(values: list[float]) -> tuple[float, float, float]:
    if not values:
        return 0.0, 0.0, 0.0
    ordered = sorted(values)
    return (
        statistics.median(ordered),
        ordered[min(int(len(ordered) * 0.95), len(ordered) - 1)],
        max(ordered),
    )


async def timed_post(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], body: dict[str, Any]
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = await client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        return {"ok": False, "error": type(exc).__name__, "ms": (time.perf_counter() - started) * 1000}
    elapsed = (time.perf_counter() - started) * 1000
    if response.status_code != 200:
        detail = ""
        try:
            detail = str(response.json().get("error", {}).get("code") or response.text[:120])
        except ValueError:
            detail = response.text[:120]
        return {"ok": False, "error": f"HTTP {response.status_code} {detail}", "ms": elapsed}
    usage = response.json().get("usage") or {}
    return {
        "ok": True,
        "ms": elapsed,
        "request_id": response.headers.get("x-mini-request-id"),
        "in": usage.get("prompt_tokens", 0),
        "out": usage.get("completion_tokens", 0),
    }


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
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="qwen")
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--gateway", default="http://127.0.0.1:8080")
    parser.add_argument("--alias", default="chat-qwen-direct", help="gateway alias to call")
    args = parser.parse_args()

    spec = PROVIDERS[args.provider]
    env = load_env()
    vendor_key = env.get(spec["env_key"], "")
    vendor_url = env.get(spec["env_url"], "").rstrip("/")
    if not vendor_key or not vendor_url:
        print(f"missing {spec['env_key']} or {spec['env_url']} in .env")
        return 1

    body = {
        "model": spec["model"],
        "messages": [{"role": "user", "content": "reply with exactly one word: ok"}],
        "max_tokens": 16,
    }
    gw_body = dict(body, model=args.alias)

    direct_ms: list[float] = []
    gateway_ms: list[float] = []
    request_ids: list[str] = []
    tokens_in = tokens_out = 0
    failures = 0

    print(f"provider={args.provider} model={spec['model']} samples={args.samples} (sequential, alternating)\n")

    async with httpx.AsyncClient(timeout=180) as client:
        for index in range(args.samples):
            direct = await timed_post(
                client, f"{vendor_url}/chat/completions", {"Authorization": f"Bearer {vendor_key}"}, body
            )
            via_gateway = await timed_post(
                client, f"{args.gateway}/v1/chat/completions", {"Authorization": f"Bearer {gateway_key()}"}, gw_body
            )
            if direct["ok"]:
                direct_ms.append(direct["ms"])
            else:
                failures += 1
            if via_gateway["ok"]:
                gateway_ms.append(via_gateway["ms"])
                if via_gateway.get("request_id"):
                    request_ids.append(str(via_gateway["request_id"]))
                tokens_in += int(via_gateway.get("in") or 0)
                tokens_out += int(via_gateway.get("out") or 0)
            else:
                failures += 1
            print(
                f"  {index + 1:2}/{args.samples}  direct={direct['ms']:7.0f} ms"
                f"   gateway={via_gateway['ms']:7.0f} ms"
                f"   overhead={via_gateway['ms'] - direct['ms']:+7.0f} ms"
            )

    d50, d95, dmax = percentiles(direct_ms)
    g50, g95, gmax = percentiles(gateway_ms)
    cost, currency = await ledger_cost(request_ids)

    # The vendor's own latency swings by hundreds of milliseconds, which hides a tens-of-ms
    # gateway cost. Paired differences use the same moment for both paths, so the vendor's noise
    # largely cancels; report the median and the interquartile range instead of the mean.
    paired = [g - d for g, d in zip(gateway_ms, direct_ms, strict=False)]
    p25 = percentiles(paired)[0]
    median_diff = percentiles(paired)[0]
    sorted_pairs = sorted(paired)
    q1 = sorted_pairs[len(sorted_pairs) // 4] if sorted_pairs else 0.0
    q3 = sorted_pairs[(3 * len(sorted_pairs)) // 4] if sorted_pairs else 0.0

    print("\n" + "=" * 62)
    print(f"{'path':<10}{'p50':>9}{'p95':>9}{'max':>9}")
    print(f"{'direct':<10}{d50:>9.0f}{d95:>9.0f}{dmax:>9.0f}")
    print(f"{'gateway':<10}{g50:>9.0f}{g95:>9.0f}{gmax:>9.0f}")
    print(f"{'diff p50':<10}{g50 - d50:>+9.0f}{g95 - d95:>+9.0f}{gmax - dmax:>+9.0f}")
    print("-" * 62)
    print(f"paired diff (gateway - direct): median {median_diff:+.0f} ms  IQR [{q1:+.0f}, {q3:+.0f}] ms")
    print(f"  (n={len(paired)}; the vendor's own spread is {dmax - min(direct_ms) if direct_ms else 0:.0f} ms)")
    print("=" * 62)
    del p25
    print(f"samples ok    direct={len(direct_ms)} gateway={len(gateway_ms)}  failures={failures}")
    print(f"tokens        in={tokens_in} out={tokens_out} (via gateway)")
    print(f"ledger cost   {cost} {currency}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
