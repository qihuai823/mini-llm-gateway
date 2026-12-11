"""Business metrics. `/metrics` used to serve only the default process collectors."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

request_total = Counter(
    "gateway_requests_total",
    "Requests handled, by route and HTTP status",
    ["route", "status"],
)

request_duration = Histogram(
    "gateway_request_duration_seconds",
    "End-to-end request duration",
    ["route"],
    buckets=DURATION_BUCKETS,
)

quota_rejections = Counter(
    "gateway_quota_rejections_total",
    "Requests refused before reaching an upstream, by reason",
    ["reason"],
)

upstream_failures = Counter(
    "gateway_upstream_failures_total",
    "Failed upstream attempts, by provider",
    ["provider"],
)

ledger_write_failures = Counter(
    "gateway_ledger_write_failures_total",
    "Ledger rows that could not be persisted; the request was failed rather than served free",
)

budget_overshoots = Counter(
    "mini_gw_budget_overshoots_total",
    "Settlements that charged more than the request reserved",
)
budget_overshoot_micros = Counter(
    "mini_gw_budget_overshoot_micros_total",
    "Micros charged beyond the reserved amount",
)
stream_cancellations = Counter(
    "gateway_stream_cancellations_total",
    "Streaming responses the client abandoned",
)

KNOWN_ROUTES = {
    "/v1/chat/completions": "chat",
    "/v1/models": "models",
    "/health": "health",
    "/ready": "ready",
    "/metrics": "metrics",
    "/admin/deployments/health": "admin_health",
}


def route_of(path: str) -> str:
    return KNOWN_ROUTES.get(path, "other")
