"""A failed attempt must remember which deployment it was, so the ledger can attribute it."""

from __future__ import annotations

import pytest

from app.config import get_settings
from app.errors import ErrorCode, GatewayError
from app.services.dispatch import run_with_fallback
from app.store.repos import DeploymentRow


def row(deployment_id: int, provider: str) -> DeploymentRow:
    return DeploymentRow(
        deployment_id=deployment_id,
        priority=deployment_id,
        weight=1,
        tier="standard",
        provider=provider,
        upstream_model=f"{provider}-model",
        base_url="https://example.invalid",
        secret_cipher=b"",
        timeouts={},
        max_concurrency=0,
    )


async def test_the_last_attempted_deployment_rides_on_the_error() -> None:
    attempted: list[int] = []

    async def always_fails(candidate: DeploymentRow) -> None:
        attempted.append(candidate.deployment_id)
        raise GatewayError(ErrorCode.upstream_error, "boom")

    with pytest.raises(GatewayError) as caught:
        await run_with_fallback(get_settings(), [row(1, "deepseek"), row(2, "qwen")], always_fails)

    assert attempted == [1, 2]
    deployment = caught.value.deployment
    assert deployment is not None
    assert deployment.provider == "qwen"  # type: ignore[attr-defined]  # DeploymentRow by construction
    assert deployment.deployment_id == 2  # type: ignore[attr-defined]


async def test_a_non_retryable_error_is_attributed_too() -> None:
    async def rejects(candidate: DeploymentRow) -> None:
        raise GatewayError(ErrorCode.invalid_request, "bad payload")

    with pytest.raises(GatewayError) as caught:
        await run_with_fallback(get_settings(), [row(7, "deepseek")], rejects)

    assert caught.value.code == ErrorCode.invalid_request
    assert caught.value.deployment is not None
    assert caught.value.deployment.deployment_id == 7  # type: ignore[attr-defined]


def test_the_slot_defaults_to_none() -> None:
    error = GatewayError(ErrorCode.upstream_error, "boom")
    assert error.deployment is None
