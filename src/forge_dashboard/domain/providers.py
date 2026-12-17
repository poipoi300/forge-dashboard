"""Canonical coding-agent provider vocabularies.

Every provider name literal is declared once here and wider vocabularies are
composed from narrower ones via PEP 586 nested `Literal[...]` so Pydantic emits
flat JSON Schema enums and `typing.get_args` returns flat tuples.
"""

from __future__ import annotations

from typing import Literal, TypeGuard, get_args

ProviderRoute = Literal["claude", "codex", "grok"]
BuiltinProvider = Literal[ProviderRoute, "opencode"]
HarnessProvider = Literal[BuiltinProvider, "custom"]
SessionProvider = Literal[BuiltinProvider, "t3"]

PROVIDER_ROUTES: tuple[ProviderRoute, ...] = get_args(ProviderRoute)
PROVIDER_ROUTE_LABELS: dict[str, str] = {
    "claude": "Claude",
    "codex": "Codex",
    "grok": "Grok",
}


def is_provider_route(value: str) -> TypeGuard[ProviderRoute]:
    """Whether `value` names one of the quota-backed provider routes."""
    return value in PROVIDER_ROUTES


__all__ = [
    "PROVIDER_ROUTES",
    "PROVIDER_ROUTE_LABELS",
    "BuiltinProvider",
    "HarnessProvider",
    "ProviderRoute",
    "SessionProvider",
    "is_provider_route",
]
