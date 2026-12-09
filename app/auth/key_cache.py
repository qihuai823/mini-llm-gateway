from __future__ import annotations

import time
from collections import OrderedDict

from app.auth.virtual_key import Principal


class KeyCache:
    """Local TTL cache in front of the key lookup. Redis tier and cross-instance eviction are M3."""

    def __init__(self, ttl_s: int, max_size: int) -> None:
        self._ttl_s = ttl_s
        self._max_size = max_size
        self._entries: OrderedDict[bytes, tuple[float, Principal]] = OrderedDict()

    def get(self, key_hash: bytes) -> Principal | None:
        entry = self._entries.get(key_hash)
        if entry is None:
            return None
        expires_at, principal = entry
        if expires_at <= time.monotonic():
            self._entries.pop(key_hash, None)
            return None
        self._entries.move_to_end(key_hash)
        return principal

    def put(self, key_hash: bytes, principal: Principal) -> None:
        self._entries[key_hash] = (time.monotonic() + self._ttl_s, principal)
        self._entries.move_to_end(key_hash)
        while len(self._entries) > self._max_size:
            self._entries.popitem(last=False)

    def evict_and_broadcast(self, key_hash: bytes) -> None:
        self._entries.pop(key_hash, None)

    def clear(self) -> None:
        self._entries.clear()
