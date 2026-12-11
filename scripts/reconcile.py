"""Recompute every priced ledger row and report rows whose stored cost disagrees."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy import select

from app.config import get_settings
from app.providers.base import Usage
from app.store.db import get_sessionmaker
from app.store.models import PriceVersion, SpendLog
from app.usage.pricing import Price, compute_cost_micros


@dataclass(frozen=True, slots=True)
class Discrepancy:
    spend_log_id: int
    stored: int
    recomputed: int


async def main() -> int:
    settings = get_settings()
    sessionmaker = get_sessionmaker(settings)

    async with sessionmaker() as session:
        prices = {row.id: _price_of(row) for row in (await session.execute(select(PriceVersion))).scalars()}
        rows = (await session.execute(select(SpendLog).where(SpendLog.price_version_id.is_not(None)))).scalars().all()

    discrepancies: list[Discrepancy] = []
    # Totals are grouped by currency: DeepSeek bills in USD and Qwen in CNY, so a single grand
    # total would be adding dollars to yuan. Per-row comparison is unaffected.
    stored_by_currency: dict[str, int] = {}
    recomputed_by_currency: dict[str, int] = {}

    for row in rows:
        price = prices.get(row.price_version_id or 0)
        if price is None:
            discrepancies.append(Discrepancy(row.id, row.cost_micros, -1))
            continue
        usage = Usage(
            input_tokens=row.input_tokens,
            cached_tokens=row.cached_tokens,
            output_tokens=row.output_tokens,
            reasoning_tokens=row.reasoning_tokens,
            source="upstream",
        )
        # Peak pricing depends on when the request ran, so the row's own timestamp is the input.
        recomputed = compute_cost_micros(usage, price, row.created_at)
        stored_by_currency[row.currency] = stored_by_currency.get(row.currency, 0) + row.cost_micros
        recomputed_by_currency[row.currency] = recomputed_by_currency.get(row.currency, 0) + recomputed
        if recomputed != row.cost_micros:
            discrepancies.append(Discrepancy(row.id, row.cost_micros, recomputed))

    await _dispose()

    print(f"priced rows:      {len(rows)}")
    for currency in sorted(stored_by_currency):
        print(
            f"  {currency}: stored={stored_by_currency[currency]} micros "
            f"recomputed={recomputed_by_currency.get(currency, 0)} micros"
        )
    print(f"discrepancies:    {len(discrepancies)}")
    for item in discrepancies[:20]:
        print(f"  spend_log {item.spend_log_id}: stored={item.stored} recomputed={item.recomputed}")
    return 1 if discrepancies else 0


def _price_of(row: PriceVersion) -> Price:
    return Price(
        version_id=row.id,
        currency=row.currency,
        input_micros_per_1m=row.input_micros_per_1m,
        cached_micros_per_1m=row.cached_micros_per_1m,
        output_micros_per_1m=row.output_micros_per_1m,
        reasoning_micros_per_1m=row.reasoning_micros_per_1m,
        peak_multiplier_bp=row.peak_multiplier_bp,
        peak_windows=tuple((int(start), int(end)) for start, end in (row.peak_windows or [])),
        peak_weekdays_only=row.peak_weekdays_only,
    )


async def _dispose() -> None:
    from app.store import db

    await db.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
