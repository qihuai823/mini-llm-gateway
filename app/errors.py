from __future__ import annotations

from enum import StrEnum
from typing import Final


class ErrorCode(StrEnum):
    invalid_request = "invalid_request"
    invalid_json = "invalid_json"
    invalid_api_key = "invalid_api_key"
    key_revoked = "key_revoked"
    key_expired = "key_expired"
    model_not_allowed = "model_not_allowed"
    model_not_found = "model_not_found"
    not_found = "not_found"
    rate_limited = "rate_limited"
    budget_exceeded = "budget_exceeded"
    budget_unevaluable = "budget_unevaluable"
    upstream_rate_limited = "upstream_rate_limited"
    upstream_insufficient_balance = "upstream_insufficient_balance"
    upstream_error = "upstream_error"
    upstream_timeout = "upstream_timeout"
    no_healthy_deployment = "no_healthy_deployment"
    payload_too_large = "payload_too_large"
    unsupported_media_type = "unsupported_media_type"
    internal_error = "internal_error"


class ErrorType(StrEnum):
    invalid_request_error = "invalid_request_error"
    authentication_error = "authentication_error"
    permission_error = "permission_error"
    not_found_error = "not_found_error"
    rate_limit_error = "rate_limit_error"
    api_error = "api_error"


CODE_TO_TYPE: Final[dict[ErrorCode, ErrorType]] = {
    ErrorCode.invalid_request: ErrorType.invalid_request_error,
    ErrorCode.invalid_json: ErrorType.invalid_request_error,
    ErrorCode.invalid_api_key: ErrorType.authentication_error,
    ErrorCode.key_revoked: ErrorType.authentication_error,
    ErrorCode.key_expired: ErrorType.authentication_error,
    ErrorCode.model_not_allowed: ErrorType.permission_error,
    ErrorCode.model_not_found: ErrorType.not_found_error,
    ErrorCode.not_found: ErrorType.not_found_error,
    ErrorCode.rate_limited: ErrorType.rate_limit_error,
    ErrorCode.budget_exceeded: ErrorType.rate_limit_error,
    ErrorCode.budget_unevaluable: ErrorType.invalid_request_error,
    ErrorCode.upstream_rate_limited: ErrorType.rate_limit_error,
    ErrorCode.upstream_insufficient_balance: ErrorType.api_error,
    ErrorCode.upstream_error: ErrorType.api_error,
    ErrorCode.upstream_timeout: ErrorType.api_error,
    ErrorCode.no_healthy_deployment: ErrorType.api_error,
    ErrorCode.payload_too_large: ErrorType.invalid_request_error,
    ErrorCode.unsupported_media_type: ErrorType.invalid_request_error,
    ErrorCode.internal_error: ErrorType.api_error,
}

CODE_TO_STATUS: Final[dict[ErrorCode, int]] = {
    ErrorCode.invalid_request: 400,
    ErrorCode.invalid_json: 400,
    ErrorCode.invalid_api_key: 401,
    ErrorCode.key_revoked: 401,
    ErrorCode.key_expired: 401,
    ErrorCode.model_not_allowed: 403,
    ErrorCode.model_not_found: 404,
    ErrorCode.not_found: 404,
    ErrorCode.rate_limited: 429,
    ErrorCode.budget_exceeded: 429,
    ErrorCode.budget_unevaluable: 402,
    ErrorCode.upstream_rate_limited: 429,
    ErrorCode.upstream_insufficient_balance: 402,
    ErrorCode.upstream_error: 502,
    ErrorCode.upstream_timeout: 504,
    ErrorCode.no_healthy_deployment: 503,
    ErrorCode.payload_too_large: 413,
    ErrorCode.unsupported_media_type: 415,
    ErrorCode.internal_error: 500,
}

GLOBAL_MAP: Final[dict[int, ErrorCode]] = {
    400: ErrorCode.invalid_request,
    401: ErrorCode.upstream_error,
    402: ErrorCode.upstream_insufficient_balance,
    403: ErrorCode.upstream_error,
    404: ErrorCode.model_not_found,
    408: ErrorCode.upstream_timeout,
    409: ErrorCode.upstream_error,
    413: ErrorCode.upstream_error,
    422: ErrorCode.invalid_request,
    429: ErrorCode.upstream_rate_limited,
    500: ErrorCode.upstream_error,
    502: ErrorCode.upstream_error,
    503: ErrorCode.upstream_error,
    504: ErrorCode.upstream_timeout,
    529: ErrorCode.upstream_error,
}

PROVIDER_OVERRIDES: Final[dict[str, dict[int, ErrorCode]]] = {
    "deepseek": {
        402: ErrorCode.upstream_insufficient_balance,
        422: ErrorCode.invalid_request,
    },
}

RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({408, 500, 502, 503, 504, 529})

RETRY_AFTER_MAX_S: Final[float] = 2.0


def map_upstream(provider: str, status: int) -> ErrorCode:
    override = PROVIDER_OVERRIDES.get(provider, {}).get(status)
    if override is not None:
        return override
    return GLOBAL_MAP.get(status, ErrorCode.upstream_error)


def should_retry_status(
    status: int,
    *,
    attempt: int,
    max_attempts: int,
    retry_after_s: float | None = None,
    retry_server_errors: bool = False,
) -> bool:
    """Single entry point for retry decisions. Callers must not test statuses inline.

    Retrying a 5xx or a timeout on the same deployment re-executes the request, and the vendor may
    have already processed (and billed) the first attempt. Server errors are therefore not retried
    by default: the cross-deployment fallback in `dispatch` already covers resilience, and it stays
    visible through the `attempts` column of the ledger.
    """
    if attempt + 1 >= max_attempts:
        return False
    if status == 429:
        return retry_after_s is not None and retry_after_s <= RETRY_AFTER_MAX_S
    if status not in RETRYABLE_STATUSES:
        return False
    return retry_server_errors


def parse_retry_after(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


class GatewayError(Exception):
    # `deployment` carries the last deployment that was tried, so a failed request can still be
    # attributed to a vendor in the ledger instead of landing as an anonymous null.
    __slots__ = ("attempts", "code", "deployment", "message", "status")

    def __init__(self, code: ErrorCode, message: str, status: int | None = None, attempts: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.attempts = attempts
        self.deployment: object | None = None

    @property
    def http_status(self) -> int:
        return self.status or CODE_TO_STATUS[self.code]

    def to_body(self, request_id: str) -> dict[str, object]:
        return {
            "error": {
                "message": self.message,
                "type": CODE_TO_TYPE[self.code].value,
                "code": self.code.value,
                "request_id": request_id,
            }
        }


def upstream_error(provider: str, status: int, message: str) -> GatewayError:
    return GatewayError(code=map_upstream(provider, status), message=message, status=None)


MAX_UPSTREAM_MESSAGE_CHARS: Final[int] = 200


def scrub_upstream_message(raw: str) -> str:
    """Upstream bodies can echo the prompt back, so only a short single line survives."""
    flattened = " ".join(raw.split())
    return flattened[:MAX_UPSTREAM_MESSAGE_CHARS]
