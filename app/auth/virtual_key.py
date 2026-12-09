from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from app.errors import ErrorCode, GatewayError

KEY_PREFIX = "sk-mini-"
VISIBLE_PREFIX_CHARS = len(KEY_PREFIX) + 4


@dataclass(frozen=True, slots=True)
class Principal:
    org_id: int
    team_id: int
    api_key_id: int
    key_name: str


@dataclass(frozen=True, slots=True)
class KeyRecord:
    api_key_id: int
    key_name: str
    status: str
    expires_at: datetime | None
    org_id: int
    team_id: int


def generate_key() -> tuple[str, bytes, str]:
    token = KEY_PREFIX + secrets.token_urlsafe(32)
    return token, hash_key(token), token[:VISIBLE_PREFIX_CHARS]


def hash_key(token: str) -> bytes:
    # High-entropy random token, so a fast hash is right here; slow KDFs are for low-entropy passwords.
    return hashlib.sha256(token.encode("utf-8")).digest()


def parse_bearer(header: str | None) -> str:
    if header is None:
        raise GatewayError(ErrorCode.invalid_api_key, "missing Authorization header")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        raise GatewayError(ErrorCode.invalid_api_key, "Authorization must use the Bearer scheme")
    stripped = token.strip()
    if not stripped:
        raise GatewayError(ErrorCode.invalid_api_key, "empty bearer token")
    return stripped


def to_principal(record: KeyRecord, now: datetime | None = None) -> Principal:
    current = now or datetime.now(UTC)
    if record.status == "revoked":
        raise GatewayError(ErrorCode.key_revoked, "this API key has been revoked")
    if record.status != "active":
        raise GatewayError(ErrorCode.invalid_api_key, f"API key is {record.status}")
    if record.expires_at is not None and record.expires_at <= current:
        raise GatewayError(ErrorCode.key_expired, "this API key has expired")
    return Principal(
        org_id=record.org_id,
        team_id=record.team_id,
        api_key_id=record.api_key_id,
        key_name=record.key_name,
    )
