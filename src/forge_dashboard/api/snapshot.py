"""Dedicated read-only, bearer-authenticated ASGI surface for remote fleet inventory snapshots.

This app intentionally mounts ONLY `GET /api/fleet/snapshot` (no `/api/services/*`, no actions,
no config writes, no WebSockets, no `/docs`, no `/openapi.json`, no SPA). It runs on an opt-in
secondary listener while the interactive/mutating dashboard API remains bound strictly to loopback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

from fastapi import FastAPI, HTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from forge_dashboard.core.host_config import (
    MAX_SNAPSHOT_TOKEN_LENGTH,
    MIN_SNAPSHOT_TOKEN_DISTINCT_CHARS,
    MIN_SNAPSHOT_TOKEN_LENGTH,
    SecretToken,
    validate_snapshot_token,
)
from forge_dashboard.core.hosts import LOOPBACK_HOSTS, trusted_host_patterns
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.domain.fleet_snapshot import FleetSnapshot, build_fleet_snapshot
from forge_dashboard.services.project_services import ProjectServicesService
from forge_dashboard.services.projects import ProjectsService

__all__ = [
    "MAX_SNAPSHOT_TOKEN_LENGTH",
    "MIN_SNAPSHOT_TOKEN_DISTINCT_CHARS",
    "MIN_SNAPSHOT_TOKEN_LENGTH",
    "SecretToken",
    "SnapshotAccessGuard",
    "create_snapshot_app",
    "validate_snapshot_token",
]

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("cache-control", "no-store"),
    ("x-content-type-options", "nosniff"),
)


def _extract_bearer_token(headers: Headers) -> str | None:
    """Return the token from a single `Authorization: Bearer <token>` header, else None."""
    values = headers.getlist("authorization")
    if len(values) != 1:
        return None
    raw = values[0]
    scheme, sep, token = raw.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return None
    if not token or len(token) > MAX_SNAPSHOT_TOKEN_LENGTH:
        return None
    if any(char.isspace() for char in token):
        return None
    return token


def _json_response(status_code: int, detail: str, *, extra_headers: dict[str, str] | None = None) -> JSONResponse:
    headers = dict(_SECURITY_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(status_code=status_code, content={"detail": detail}, headers=headers)


class SnapshotAccessGuard:
    """Enforce bearer authentication, non-browser isolation, read-only GET, and security headers."""

    def __init__(self, app: ASGIApp, *, secret: SecretToken) -> None:
        self.app = app
        self._secret = secret

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope["type"]
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        # Browser pages send `Origin`; reject before auth so cross-origin scripts cannot probe the endpoint.
        if headers.getlist("origin"):
            await _json_response(403, "Forbidden origin")(scope, receive, send)
            return

        token = _extract_bearer_token(headers)
        if token is None or not self._secret.matches(token):
            await _json_response(401, "Unauthorized", extra_headers={"WWW-Authenticate": "Bearer"})(
                scope, receive, send
            )
            return

        if scope_type == "websocket":
            await _json_response(403, "WebSocket connections are not permitted")(scope, receive, send)
            return

        if scope.get("query_string"):
            await _json_response(400, "Query parameters are not permitted")(scope, receive, send)
            return

        if scope["method"] != "GET":
            await _json_response(403, "Read-only surface")(scope, receive, send)
            return

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS:
                    mutable[name] = value
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def create_snapshot_app(
    runtime: Runtime,
    *,
    bearer_token: str | SecretToken,
    allowed_hosts: Iterable[str] = LOOPBACK_HOSTS,
    ready: asyncio.Event | None = None,
) -> FastAPI:
    """Build the isolated read-only ASGI app serving `GET /api/fleet/snapshot`.

    Args:
        runtime: The shared dashboard runtime (owned and started by the loopback app).
        bearer_token: Required bearer token (validated and wrapped in `SecretToken`).
        allowed_hosts: Explicit non-empty host allowlist for `Host` header verification (no wildcards).
        ready: Optional readiness event shared with the loopback app; returns 503 until set.
    """
    secret = bearer_token if isinstance(bearer_token, SecretToken) else SecretToken(bearer_token)
    _hosts, patterns = trusted_host_patterns(allowed_hosts)

    app = FastAPI(
        title="forge dashboard fleet snapshot",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # Starlette add_middleware is LIFO: add SnapshotAccessGuard first so TrustedHostMiddleware runs outermost.
    app.add_middleware(SnapshotAccessGuard, secret=secret)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=patterns, www_redirect=False)

    @app.get("/api/fleet/snapshot", operation_id="fleet_snapshot")
    async def fleet_snapshot() -> FleetSnapshot:
        if ready is not None and not ready.is_set():
            raise HTTPException(status_code=503, detail="starting")
        projects_service = runtime.services.get("projects")
        if not isinstance(projects_service, ProjectsService):
            raise HTTPException(status_code=503, detail="projects service unavailable")
        summaries, hidden_ids = projects_service.all_summaries()
        services_service = runtime.services.get("services")
        if isinstance(services_service, ProjectServicesService):
            service_statuses = services_service.state.services
            deployment_statuses = services_service.state.deployments
        else:
            service_statuses = []
            deployment_statuses = []
        return build_fleet_snapshot(
            summaries,
            hidden_ids=hidden_ids,
            services=service_statuses,
            deployments=deployment_statuses,
            machine=projects_service.config.machine_label,
            loaded=projects_service.state.loaded,
        )

    return app
