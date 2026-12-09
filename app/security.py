from __future__ import annotations

import ipaddress
from typing import Final
from urllib.parse import urlsplit

BLOCKED_SUFFIXES: Final[tuple[str, ...]] = (".internal", ".local", ".localhost")
BLOCKED_NAMES: Final[frozenset[str]] = frozenset({"localhost", "metadata.google.internal"})


class UnsafeURLError(ValueError):
    pass


def validate_base_url(raw: str, *, allow_loopback: bool = False) -> str:
    parts = urlsplit(raw)

    if parts.scheme not in {"http", "https"}:
        raise UnsafeURLError("upstream base_url must use http or https")
    if parts.scheme == "http" and not allow_loopback:
        raise UnsafeURLError("upstream base_url must use https")
    if parts.username or parts.password:
        raise UnsafeURLError("credentials in base_url are not allowed")

    host = (parts.hostname or "").lower()
    if not host:
        raise UnsafeURLError("upstream base_url has no host")

    if host in BLOCKED_NAMES or host.endswith(BLOCKED_SUFFIXES):
        if not allow_loopback:
            raise UnsafeURLError(f"host {host!r} is not allowed")
        if host != "localhost":
            raise UnsafeURLError(f"host {host!r} is not allowed")

    ip = _literal_ip(host)
    if ip is not None and _is_blocked_ip(ip, allow_loopback=allow_loopback):
        raise UnsafeURLError(f"ip {host!r} is not allowed")

    return raw


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool) -> bool:
    # DNS is not resolved here on purpose: a resolve-then-connect check is racy anyway.
    # Literal-IP and suffix rules cover the realistic SSRF payloads; DNS pinning is P1.
    if allow_loopback and ip.is_loopback:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified
