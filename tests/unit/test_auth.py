from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.auth.key_cache import KeyCache
from app.auth.virtual_key import (
    KeyRecord,
    Principal,
    generate_key,
    hash_key,
    parse_bearer,
    to_principal,
)
from app.errors import ErrorCode, GatewayError


def _record(**overrides: object) -> KeyRecord:
    base: dict[str, object] = {
        "api_key_id": 1,
        "key_name": "prod",
        "status": "active",
        "expires_at": None,
        "org_id": 10,
        "team_id": 20,
    }
    base.update(overrides)
    return KeyRecord(**base)  # type: ignore[arg-type]


def test_generated_keys_are_prefixed_and_hashable() -> None:
    token, digest, prefix = generate_key()
    assert token.startswith("sk-mini-")
    assert prefix == token[: len("sk-mini-") + 4]
    assert digest == hash_key(token)
    assert len(digest) == 32


def test_two_generated_keys_never_collide() -> None:
    first, first_hash, _ = generate_key()
    second, second_hash, _ = generate_key()
    assert first != second
    assert first_hash != second_hash


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "Bearer   "])
def test_malformed_authorization_headers_are_rejected(header: str | None) -> None:
    with pytest.raises(GatewayError) as caught:
        parse_bearer(header)
    assert caught.value.code is ErrorCode.invalid_api_key


def test_bearer_token_is_extracted_case_insensitively() -> None:
    assert parse_bearer("bearer sk-mini-abc") == "sk-mini-abc"
    assert parse_bearer("Bearer  sk-mini-abc  ") == "sk-mini-abc"


def test_active_key_becomes_principal() -> None:
    principal = to_principal(_record())
    assert principal == Principal(org_id=10, team_id=20, api_key_id=1, key_name="prod")


def test_revoked_and_expired_keys_fail_with_distinct_codes() -> None:
    with pytest.raises(GatewayError) as revoked:
        to_principal(_record(status="revoked"))
    assert revoked.value.code is ErrorCode.key_revoked

    with pytest.raises(GatewayError) as expired:
        to_principal(_record(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert expired.value.code is ErrorCode.key_expired

    with pytest.raises(GatewayError) as unknown_state:
        to_principal(_record(status="frozen"))
    assert unknown_state.value.code is ErrorCode.invalid_api_key


def test_key_expiring_in_future_is_still_valid() -> None:
    principal = to_principal(_record(expires_at=datetime.now(UTC) + timedelta(hours=1)))
    assert principal.team_id == 20


def test_cache_hit_avoids_repeat_lookup_and_respects_ttl() -> None:
    principal = Principal(org_id=10, team_id=20, api_key_id=1, key_name="prod")
    cache = KeyCache(ttl_s=60, max_size=2)
    cache.put(b"k1", principal)
    assert cache.get(b"k1") == principal

    cache.evict_and_broadcast(b"k1")
    assert cache.get(b"k1") is None

    expiring = KeyCache(ttl_s=0, max_size=2)
    expiring.put(b"k1", principal)
    assert expiring.get(b"k1") is None


def test_cache_evicts_least_recently_used_entry() -> None:
    cache = KeyCache(ttl_s=60, max_size=2)
    first = Principal(org_id=1, team_id=1, api_key_id=1, key_name="a")
    second = Principal(org_id=1, team_id=1, api_key_id=2, key_name="b")
    third = Principal(org_id=1, team_id=1, api_key_id=3, key_name="c")
    cache.put(b"a", first)
    cache.put(b"b", second)
    cache.get(b"a")
    cache.put(b"c", third)
    assert cache.get(b"b") is None
    assert cache.get(b"a") == first
