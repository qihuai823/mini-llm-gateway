from __future__ import annotations

import pytest

from app.errors import (
    PROVIDER_OVERRIDES,
    ErrorCode,
    GatewayError,
    map_upstream,
    parse_retry_after,
    scrub_upstream_message,
    should_retry_status,
)


def test_unknown_upstream_status_falls_back_to_upstream_error() -> None:
    assert map_upstream("deepseek", 418) is ErrorCode.upstream_error


def test_provider_override_takes_priority_over_global_map(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PROVIDER_OVERRIDES, "probe", {418: ErrorCode.invalid_request})
    assert map_upstream("probe", 418) is ErrorCode.invalid_request
    assert map_upstream("deepseek", 418) is ErrorCode.upstream_error


def test_balance_exhaustion_is_distinct_from_our_own_budget() -> None:
    assert map_upstream("deepseek", 402) is ErrorCode.upstream_insufficient_balance
    assert map_upstream("deepseek", 429) is ErrorCode.upstream_rate_limited


@pytest.mark.parametrize(
    ("status", "attempt", "retry_after", "expected"),
    [
        # Server errors are NOT retried on the same deployment by default: the first attempt may
        # have been processed (and billed) by the vendor. Cross-deployment fallback covers
        # resilience instead. See `should_retry_status`.
        (500, 0, None, False),
        (500, 1, None, False),
        (503, 0, None, False),
        (429, 0, 1.0, True),
        (429, 0, 5.0, False),
        (429, 0, None, False),
        (429, 1, 0.1, False),
        (400, 0, None, False),
        (401, 0, None, False),
    ],
)
def test_retry_decision_is_centralized(status: int, attempt: int, retry_after: float | None, expected: bool) -> None:
    assert should_retry_status(status, attempt=attempt, max_attempts=2, retry_after_s=retry_after) is expected


def test_server_error_retry_can_be_enabled_explicitly() -> None:
    assert should_retry_status(503, attempt=0, max_attempts=2, retry_server_errors=True) is True
    assert should_retry_status(503, attempt=1, max_attempts=2, retry_server_errors=True) is False


def test_retry_after_parsing_rejects_garbage() -> None:
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after("0") == 0.0
    assert parse_retry_after("-3") is None
    assert parse_retry_after("soon") is None
    assert parse_retry_after(None) is None


def test_gateway_error_body_matches_openai_shape() -> None:
    error = GatewayError(ErrorCode.model_not_allowed, "nope")
    body = error.to_body("rid-1")
    assert body["error"]["code"] == "model_not_allowed"
    assert body["error"]["type"] == "permission_error"
    assert body["error"]["request_id"] == "rid-1"
    assert error.http_status == 403


def test_upstream_message_is_flattened_and_truncated() -> None:
    raw = "bad\n\nrequest  " + "x" * 500
    cleaned = scrub_upstream_message(raw)
    assert "\n" not in cleaned
    assert len(cleaned) == 200
