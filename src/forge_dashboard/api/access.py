"""Who may talk to the API: the host names it is reached by, and the origins browsers may call it from.

The API runs code on this machine (launcher commands, merges, pushes, artifact deletion) and streams every state,
log, and transcript, so a web page the maintainer happens to visit must never be able to drive it. Two attacks
reach a loopback-only server through the browser:

- DNS rebinding re-resolves the attacker's own host name to 127.0.0.1, which makes the API same-origin for the page.
  The request still carries the attacker's name in `Host`, so only the names the dashboard is reached by are served.
- A cross-site page fetches or opens a WebSocket to the loopback address. Browsers always send `Origin` on those,
  so an `Origin` that is not one of ours is refused. A request without `Origin` (curl, the CLI, the runner's
  readiness probe) is not browser-borne and passes.

An origin is accepted for the same names as a host, with any port, so the Bun dev server on another loopback port
keeps working.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from forge_dashboard.core.hosts import LOOPBACK_HOSTS, is_loopback_host, parse_host_name, trusted_host_patterns

__all__ = [
    "LOOPBACK_HOSTS",
    "OriginGuard",
    "is_loopback_host",
    "origin_host",
    "parse_host_name",
    "restrict_access",
]


def origin_host(origin: str) -> str | None:
    """The host of an `Origin` header value; None for `null` and for anything that is not an http(s) origin."""
    try:
        parts = urlsplit(origin)
        host = parts.hostname
    except ValueError:
        return None
    return host if parts.scheme in ("http", "https") and host else None


class OriginGuard:
    """Refuse HTTP requests and WebSocket handshakes whose `Origin` is present and not one of `allowed_hosts`."""

    def __init__(self, app: ASGIApp, allowed_hosts: frozenset[str]) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            origin = Headers(scope=scope).get("origin")
            if origin is not None and origin_host(origin) not in self.allowed_hosts:
                await PlainTextResponse("Forbidden origin", status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def restrict_access(app: FastAPI, allowed_hosts: Iterable[str]) -> None:
    """Serve `app` only under `allowed_hosts` and only to origins on them.

    Raises:
        ValueError: when `allowed_hosts` is empty or a name is not a plain host name or IP address.
    """
    hosts, patterns = trusted_host_patterns(allowed_hosts)
    app.add_middleware(OriginGuard, allowed_hosts=hosts)
    # Starlette's `www.` redirect would answer a name we never offered.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=patterns, www_redirect=False)
