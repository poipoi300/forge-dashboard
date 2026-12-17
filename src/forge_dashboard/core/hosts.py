"""Pure host-name normalization, loopback classification, and TrustedHost patterns.

Kept in `core/` (standard library only) so host configuration, the CLI, and the API access
guards share one parser without pulling ASGI dependencies into core modules.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_DNS_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


def _ip_literal(name: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(name)
    except ValueError:
        return None


def is_loopback_host(host: str) -> bool:
    """Whether binding `host` keeps the server reachable from this computer only."""
    name = host.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    literal = _ip_literal(name)
    return name == "localhost" or (literal is not None and literal.is_loopback)


def parse_host_name(text: str) -> str:
    """A bare host name or IP literal in the form `Host` and `Origin` carry it: lower-case, no brackets.

    Raises:
        ValueError: for a wildcard, a port, a scheme, a path, or anything else that is not exactly one host.
    """
    name = text.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    literal = _ip_literal(name)
    if literal is not None:
        return literal.compressed
    if name and all(_DNS_LABEL.fullmatch(label) for label in name.split(".")):
        return name
    raise ValueError(f"{text!r} is not a plain host name or IP address (no wildcard, port, scheme, or path)")


def trusted_host_patterns(allowed_hosts: Iterable[str]) -> tuple[frozenset[str], list[str]]:
    """Normalize `allowed_hosts` and format Starlette `TrustedHostMiddleware` patterns (IPv6 bracketed).

    Raises:
        ValueError: when `allowed_hosts` is empty or contains an invalid host name.
    """
    hosts = frozenset(parse_host_name(name) for name in allowed_hosts)
    if not hosts:
        raise ValueError("at least one allowed host is required")
    # Starlette keeps IPv6 literals in brackets when it parses `Host`.
    patterns = [f"[{host}]" if ":" in host else host for host in sorted(hosts)]
    return hosts, patterns
