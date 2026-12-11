"""Independent pricing oracle for the evaluation.

Why this exists: `scripts/reconcile.py` imports the gateway's own `compute_cost_micros`, so it can
only prove the ledger is *self-consistent*. This script re-implements the rule from scratch and
must not import anything from `app.*` (enforced by `tests/unit/test_oracle_isolation.py`).

Modes:

    python scripts/eval/oracle.py --selftest          # prove the oracle itself against hand math
    python scripts/eval/oracle.py --mode ledger       # recompute stored ledger rows
    python scripts/eval/oracle.py --mode ledger --since 2026-12-11T00:00:00
    python scripts/eval/oracle.py --mode fixtures --fixtures docs/fixtures/eval

The pricing rules implemented here (deliberately, from the vendor documentation):

* prices are micros of currency per 1M tokens;
* `cached` tokens are a SUBSET of input and are billed at the cached rate instead of the input rate;
* `reasoning` tokens are a SUBSET of output; when a vendor has no separate reasoning price they are
  billed at the output rate;
* a peak window multiplies every rate by `peak_multiplier_bp / 10000`;
* the final cost is rounded UP to one micro.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
TOKENS_PER_UNIT = 1_000_000
BASIS_POINTS = 10_000


@dataclass(frozen=True, slots=True)
class PriceRow:
    version_id: int
    currency: str
    input_micros: int
    cached_micros: int
    output_micros: int
    reasoning_micros: int | None
    peak_multiplier_bp: int | None
    peak_windows: tuple[tuple[int, int], ...]
    peak_weekdays_only: bool


@dataclass(frozen=True, slots=True)
class Counts:
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    reasoning_tokens: int


def is_peak(price: PriceRow, at: datetime | None) -> bool:
    if price.peak_multiplier_bp is None or not price.peak_windows or at is None:
        return False
    if price.peak_weekdays_only and at.weekday() >= 5:
        return False
    minute = at.hour * 60 + at.minute
    return any(start <= minute < end for start, end in price.peak_windows)


def compute_micros(counts: Counts, price: PriceRow, at: datetime | None) -> int:
    # Clamp the two subset fields before pricing: a vendor reporting cached > input must not
    # produce a negative billable input.
    cached = min(max(counts.cached_tokens, 0), max(counts.input_tokens, 0))
    reasoning = min(max(counts.reasoning_tokens, 0), max(counts.output_tokens, 0))
    plain_input = max(counts.input_tokens - cached, 0)
    plain_output = max(counts.output_tokens - reasoning, 0)

    reasoning_rate = price.reasoning_micros if price.reasoning_micros is not None else price.output_micros
    numerator = (
        plain_input * price.input_micros
        + cached * price.cached_micros
        + plain_output * price.output_micros
        + reasoning * reasoning_rate
    )
    if numerator <= 0:
        return 0

    denominator = TOKENS_PER_UNIT
    if is_peak(price, at) and price.peak_multiplier_bp is not None:
        numerator *= price.peak_multiplier_bp
        denominator *= BASIS_POINTS
    return math.ceil(numerator / denominator)


# ---------------------------------------------------------------------------------------------
# self-test: hand-computed values, independent of any database
# ---------------------------------------------------------------------------------------------

QWEN = PriceRow(
    version_id=1,
    currency="CNY",
    input_micros=800_000,  # ¥0.8 / 1M
    cached_micros=100_000,  # ¥0.1 / 1M
    output_micros=2_700_000,  # ¥2.7 / 1M
    reasoning_micros=None,
    peak_multiplier_bp=None,
    peak_windows=(),
    peak_weekdays_only=True,
)

DEEPSEEK_FLASH = PriceRow(
    version_id=2,
    currency="USD",
    input_micros=150_000,  # $0.15 / 1M off-peak
    cached_micros=3_000,  # $0.003 / 1M
    output_micros=600_000,  # $0.60 / 1M
    reasoning_micros=None,
    peak_multiplier_bp=20_000,
    peak_windows=((60, 240), (360, 600)),
    peak_weekdays_only=True,
)

THURSDAY_NOON = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
THURSDAY_PEAK = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
SATURDAY_PEAK = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)

SELFTESTS: list[tuple[str, Counts, PriceRow, datetime | None, int]] = [
    # 1M in + 1M out at Qwen rates: 800_000 + 2_700_000
    ("qwen 1M/1M", Counts(1_000_000, 0, 1_000_000, 0), QWEN, None, 3_500_000),
    # all input cached: 100_000
    ("qwen all cached", Counts(1_000_000, 1_000_000, 0, 0), QWEN, None, 100_000),
    # reasoning billed at output rate when no separate price: 2_700_000
    ("qwen reasoning=output rate", Counts(0, 0, 1_000_000, 1_000_000), QWEN, None, 2_700_000),
    # off-peak: 150_000
    ("deepseek off-peak", Counts(1_000_000, 0, 0, 0), DEEPSEEK_FLASH, THURSDAY_NOON, 150_000),
    # peak doubles it: 300_000
    ("deepseek peak", Counts(1_000_000, 0, 0, 0), DEEPSEEK_FLASH, THURSDAY_PEAK, 300_000),
    # weekend inside the window stays off-peak
    ("deepseek weekend", Counts(1_000_000, 0, 0, 0), DEEPSEEK_FLASH, SATURDAY_PEAK, 150_000),
    # a single token still rounds up to one micro
    ("round up", Counts(1, 0, 0, 0), QWEN, None, 1),
    # cached > input is clamped, not negative
    ("clamp cached", Counts(10, 999, 0, 0), QWEN, None, 1),
    # zero everything
    ("zero", Counts(0, 0, 0, 0), QWEN, None, 0),
]


def selftest() -> int:
    failures = 0
    for name, counts, price, at, expected in SELFTESTS:
        actual = compute_micros(counts, price, at)
        ok = actual == expected
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  {name:32} expected={expected} actual={actual}")
    print(f"\n{len(SELFTESTS) - failures}/{len(SELFTESTS)} passed")
    return 1 if failures else 0


# ---------------------------------------------------------------------------------------------
# database modes
# ---------------------------------------------------------------------------------------------


def dsn() -> str:
    raw = ""
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("MINI_GW_DATABASE_URL="):
                raw = line.partition("=")[2].strip()
    import os

    raw = os.environ.get("MINI_GW_DATABASE_URL", raw)
    if not raw:
        raise SystemExit("MINI_GW_DATABASE_URL not found")
    return raw.replace("postgresql+asyncpg://", "postgresql://")


async def load_prices(conn: asyncpg.Connection) -> dict[int, PriceRow]:
    rows = await conn.fetch(
        "select id, currency, input_micros_per_1m, cached_micros_per_1m, output_micros_per_1m,"
        " reasoning_micros_per_1m, peak_multiplier_bp, peak_windows, peak_weekdays_only"
        " from price_versions"
    )
    prices: dict[int, PriceRow] = {}
    for row in rows:
        windows = row["peak_windows"]
        if isinstance(windows, str):  # asyncpg hands JSON columns back as text
            windows = json.loads(windows)
        windows = windows or []
        prices[row["id"]] = PriceRow(
            version_id=row["id"],
            currency=row["currency"],
            input_micros=row["input_micros_per_1m"],
            cached_micros=row["cached_micros_per_1m"],
            output_micros=row["output_micros_per_1m"],
            reasoning_micros=row["reasoning_micros_per_1m"],
            peak_multiplier_bp=row["peak_multiplier_bp"],
            peak_windows=tuple((int(a), int(b)) for a, b in windows),
            peak_weekdays_only=row["peak_weekdays_only"],
        )
    return prices


async def mode_ledger(since: datetime | None) -> int:
    conn = await asyncpg.connect(dsn())
    # The only interpolated part is a fixed column list; the timestamp is a bound parameter.
    base_query = (
        "select id, request_id, created_at, currency, price_version_id, input_tokens,"
        " cached_tokens, output_tokens, reasoning_tokens, cost_micros, estimated"
        " from spend_logs where price_version_id is not null"
    )
    query = base_query + (" and created_at >= $1" if since else "") + " order by id"  # noqa: S608
    try:
        prices = await load_prices(conn)
        rows = await conn.fetch(query, *([since] if since else []))
    finally:
        await conn.close()

    if not rows:
        print("no priced ledger rows")
        return 0

    mismatches = 0
    totals: dict[str, list[int]] = {}
    estimated = 0
    for row in rows:
        price = prices.get(row["price_version_id"])
        if price is None:
            print(f"  row {row['id']}: price version {row['price_version_id']} missing")
            mismatches += 1
            continue
        counts = Counts(
            input_tokens=row["input_tokens"],
            cached_tokens=row["cached_tokens"],
            output_tokens=row["output_tokens"],
            reasoning_tokens=row["reasoning_tokens"],
        )
        expected = compute_micros(counts, price, row["created_at"])
        totals.setdefault(row["currency"], [0, 0])
        totals[row["currency"]][0] += row["cost_micros"]
        totals[row["currency"]][1] += expected
        if row["estimated"]:
            estimated += 1
        if expected != row["cost_micros"] and not row["estimated"]:
            mismatches += 1
            print(
                f"  row {row['id']}: stored={row['cost_micros']} oracle={expected}"
                f" tokens={counts} at={row['created_at']}"
            )

    print(f"rows                {len(rows)}")
    for currency, (stored, oracle) in sorted(totals.items()):
        print(f"  {currency}: stored={stored} oracle={oracle}")
    print(f"estimated rows      {estimated} (excluded from mismatch count: their tokens are guesses)")
    print(f"mismatches          {mismatches}")
    return 1 if mismatches else 0


async def mode_fixtures(fixtures: list[tuple[Path, dict[str, Any]]]) -> int:
    """Compare captured raw upstream usage against the ledger row for the same request id."""
    if not fixtures:
        print("no fixtures to check")
        return 1

    conn = await asyncpg.connect(dsn())
    try:
        prices = await load_prices(conn)
        mismatches = 0
        for path, payload in fixtures:
            request_id = str(payload.get("request_id", "")).replace("-", "")
            usage = payload.get("usage") or {}
            row = await conn.fetchrow(
                "select input_tokens, cached_tokens, output_tokens, reasoning_tokens,"
                " cost_micros, currency, price_version_id, created_at"
                " from spend_logs where replace(request_id::text, '-', '') = $1",
                request_id,
            )
            if row is None:
                print(f"FAIL  {path.name}: no ledger row for request {request_id[:8]}")
                mismatches += 1
                continue

            details = usage.get("prompt_tokens_details") or {}
            out_details = usage.get("completion_tokens_details") or {}
            counts = Counts(
                input_tokens=int(usage.get("prompt_tokens") or 0),
                cached_tokens=int(details.get("cached_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                reasoning_tokens=int(out_details.get("reasoning_tokens") or 0),
            )
            ledger_counts = Counts(
                input_tokens=row["input_tokens"],
                cached_tokens=row["cached_tokens"],
                output_tokens=row["output_tokens"],
                reasoning_tokens=row["reasoning_tokens"],
            )
            price = prices.get(row["price_version_id"] or 0)
            expected = compute_micros(ledger_counts, price, row["created_at"]) if price else -1

            tokens_ok = counts == ledger_counts
            cost_ok = expected == row["cost_micros"]
            if not (tokens_ok and cost_ok):
                mismatches += 1
            print(
                f"{'PASS' if tokens_ok and cost_ok else 'FAIL'}  {path.name:28}"
                f" tokens {counts} vs ledger {ledger_counts}"
                f" cost {row['cost_micros']} vs oracle {expected}"
            )
    finally:
        await conn.close()

    print(f"\nfixtures {len(fixtures)}  mismatches {mismatches}")
    return 1 if mismatches else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--mode", choices=["ledger", "fixtures"], default="ledger")
    parser.add_argument("--since", default=None, help="ISO timestamp, ledger mode only")
    parser.add_argument("--fixtures", default="docs/fixtures/eval")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    if args.mode == "fixtures":
        directory = Path(args.fixtures)
        loaded = [(path, json.loads(path.read_text(encoding="utf-8"))) for path in sorted(directory.glob("*.json"))]
        return asyncio.run(mode_fixtures(loaded))
    since = datetime.fromisoformat(args.since).replace(tzinfo=UTC) if args.since else None
    return asyncio.run(mode_ledger(since))


if __name__ == "__main__":
    sys.exit(main())
