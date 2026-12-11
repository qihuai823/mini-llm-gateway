"""Option C: the reservation covers reasoning tokens, and any overshoot is recorded, not hidden."""

from __future__ import annotations

import httpx
import pytest

from app.config import get_settings
from app.main import app
from app.metrics import budget_overshoots
from app.providers.base import ChatRequest
from app.quota.budget import estimate_micros
from app.services.ledger_writer import note_overshoot
from app.usage.pricing import Price

pytestmark = pytest.mark.asyncio

PRICE = Price(
    version_id=0,
    currency="CNY",
    input_micros_per_1m=800_000,
    cached_micros_per_1m=100_000,
    output_micros_per_1m=2_700_000,
    reasoning_micros_per_1m=2_700_000,
    peak_multiplier_bp=10_000,
    peak_windows=(),
    peak_weekdays_only=False,
)


@pytest.fixture
async def client() -> httpx.AsyncClient:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as http:
            yield http


def test_the_reservation_budgets_reasoning_tokens() -> None:
    settings = get_settings()
    request = ChatRequest(alias="a", messages=({"role": "user", "content": "hi"},), max_tokens=1)

    reserve = estimate_micros(PRICE, request, settings)
    output_only = 1 * 2_700_000 // 1_000_000

    # Reasoning tokens are billed but bounded by nothing, so the reservation must not stop at
    # max_tokens: with max_tokens=1 the measured overshoot was 23x before this change.
    assert reserve > output_only * settings.reasoning_reserve_tokens // 2


def test_a_larger_reasoning_budget_reserves_more() -> None:
    settings = get_settings()
    request = ChatRequest(alias="a", messages=({"role": "user", "content": "hi"},), max_tokens=1)

    small = settings.model_copy(update={"reasoning_reserve_tokens": 0})
    large = settings.model_copy(update={"reasoning_reserve_tokens": 4096})

    assert estimate_micros(PRICE, request, large) > estimate_micros(PRICE, request, small)


def test_note_overshoot_counts_only_real_overshoot() -> None:
    before = budget_overshoots._value.get()  # type: ignore[attr-defined]  # prometheus counter

    note_overshoot(request_id=__import__("uuid").uuid4(), alias="a", reserved=100, actual=50)
    note_overshoot(request_id=__import__("uuid").uuid4(), alias="a", reserved=None, actual=500)
    assert budget_overshoots._value.get() == before  # type: ignore[attr-defined]

    note_overshoot(request_id=__import__("uuid").uuid4(), alias="a", reserved=100, actual=250)
    assert budget_overshoots._value.get() == before + 1  # type: ignore[attr-defined]


async def test_the_ledger_records_what_was_reserved(client: httpx.AsyncClient, tenant: dict[str, object]) -> None:
    # A budget has to exist, or there is no reservation to record.
    from sqlalchemy import text as sql

    from app.store.db import get_sessionmaker

    settings = get_settings()
    async with get_sessionmaker(settings)() as session:
        await session.execute(
            sql(
                "insert into budgets (scope_type, scope_id, period, limit_micros, action)"
                " values ('team', :team, 'monthly', 10000000, 'block')"
            ),
            {"team": tenant["team_id"]},
        )
        await session.commit()

    headers = {"Authorization": f"Bearer {tenant['token']}"}
    alias = tenant["aliases"]["itest-ok"]

    chat = await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": alias, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )
    assert chat.status_code == 200
    request_id = chat.headers["x-mini-request-id"]

    detail = await client.get(f"/v1/requests/{request_id}", headers=headers)
    body = detail.json()
    assert body["reserved_micros"] is not None
    assert body["reserved_micros"] >= body["cost_micros"]
