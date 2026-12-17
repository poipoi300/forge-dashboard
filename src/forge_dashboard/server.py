"""Run the API (and the built UI) under uvicorn.

uv run -m forge_dashboard.server --port 8760

The runner starts this as its `api` service. It runs uvicorn inside our own
event loop rather than through `uvicorn.run`, so the loop is the platform
default (Proactor on Windows), which is the only one that supports the
subprocesses every job needs.

The API runs code on this machine, so it listens on loopback and answers only
to loopback `Host` and `Origin` values. To reach it from another computer, bind
a non-loopback `--host` and name every host name clients will type with
`--allow-host`:

uv run -m forge_dashboard.server --port 8760 --host 0.0.0.0 --allow-host dashboard.lan

Anyone who can reach that address controls this machine; put it behind a
network you trust. To expose only read-only fleet inventory over a LAN while
keeping the interactive API bound to loopback, configure `[snapshot]` in
`<data_dir>/host.toml` with bearer authentication.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from types import FrameType

import uvicorn
from fastapi import FastAPI

from forge_dashboard.api.access import LOOPBACK_HOSTS, is_loopback_host, parse_host_name
from forge_dashboard.api.app import create_app
from forge_dashboard.api.routes import ROUTE_INSTALLERS
from forge_dashboard.api.snapshot import create_snapshot_app
from forge_dashboard.container import build_runtime
from forge_dashboard.core.host_config import (
    SNAPSHOT_SECRET_ENV_VARS,
    HostConfig,
    HostConfigError,
    SecretToken,
    SnapshotHostConfig,
    load_host_config,
    resolve_snapshot_token,
)
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATIC = REPO_ROOT / "web" / "dist"
WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})
# Exceeds Supervisor.stop_all(timeout_s=20.0) so normal main-server lifespan teardown is never truncated.
_MAIN_SHUTDOWN_GRACE_S = 30.0
_SNAPSHOT_SHUTDOWN_GRACE_S = 5.0


def advertised_host(host: str) -> str:
    """The name a client on this computer uses to reach a server bound to `host`, in URL form."""
    if host in WILDCARD_HOSTS:
        return "127.0.0.1"
    return f"[{host}]" if ":" in host else host


def build_app(
    paths: DataPaths,
    static_dir: Path | None,
    url: str,
    allowed_hosts: Iterable[str] = LOOPBACK_HOSTS,
    *,
    host_config: HostConfig | None = None,
    ready_event: asyncio.Event | None = None,
) -> tuple[Runtime, FastAPI]:
    runtime = build_runtime(paths, host_config=host_config)
    runtime.dashboard_url = url

    async def on_ready(ready_runtime: Runtime) -> None:
        ready_runtime.paths.server_file.write_text(json.dumps({"url": url}), encoding="utf-8")

    app = create_app(
        runtime,
        static_dir=static_dir,
        route_installers=ROUTE_INSTALLERS,
        on_ready=on_ready,
        allowed_hosts=allowed_hosts,
        ready_event=ready_event,
    )
    return runtime, app


def server_endpoint(host: str, port: int, allow_hosts: Iterable[str]) -> tuple[str, frozenset[str]]:
    """The URL written to `server.json` and the host names the API serves: loopback, `allow_hosts`, and that URL's."""
    url_host = advertised_host(host)
    return f"http://{url_host}:{port}", frozenset({*LOOPBACK_HOSTS, *allow_hosts, parse_host_name(url_host)})


def snapshot_allowed_hosts(config: SnapshotHostConfig) -> frozenset[str]:
    """Host names accepted by the opt-in snapshot listener (`LOOPBACK_HOSTS` included only for loopback binds)."""
    if is_loopback_host(config.host):
        return LOOPBACK_HOSTS | {config.host} | frozenset(config.allowed_hosts)
    return frozenset(config.allowed_hosts)


class _SnapshotServer(uvicorn.Server):
    """Secondary uvicorn server whose lifecycle is coordinated by the main server without signal-handler clashes."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _CoordinatedMainServer(uvicorn.Server):
    """Main uvicorn server that propagates exit signals to its companion snapshot listener."""

    def __init__(self, config: uvicorn.Config, *, peer: uvicorn.Server) -> None:
        super().__init__(config)
        self._peer = peer

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        super().handle_exit(sig, frame)
        self._peer.should_exit = True
        self._peer.force_exit = self.force_exit


class _ServerExit(RuntimeError):
    """Wraps uvicorn's `sys.exit(code)` inside a task so it cannot bypass dual-server cleanup."""

    def __init__(self, code: str | int | None) -> None:
        super().__init__(f"server exited with code {code}")
        self.code = code


async def _run_server(server: uvicorn.Server) -> None:
    try:
        await server.serve()
    except SystemExit as exit_error:
        raise _ServerExit(exit_error.code) from None


async def _serve_dual(main_server: uvicorn.Server, snapshot_server: uvicorn.Server) -> None:
    main_task = asyncio.create_task(_run_server(main_server), name="dashboard-api")
    snapshot_task = asyncio.create_task(_run_server(snapshot_server), name="dashboard-snapshot")
    tasks = (main_task, snapshot_task)
    cancelled = False
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        cancelled = True
    finally:
        main_server.should_exit = True
        snapshot_server.should_exit = True
        pending = [task for task in tasks if not task.done()]
        if pending:
            timeout = _MAIN_SHUTDOWN_GRACE_S if main_task in pending else _SNAPSHOT_SHUTDOWN_GRACE_S
            _done, still_pending = await asyncio.wait(pending, timeout=timeout)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)

    # Retrieve exceptions from every finished task first so none leak as unretrieved task exceptions.
    failures = [task.exception() for task in tasks if task.done() and not task.cancelled()]

    if cancelled:
        raise asyncio.CancelledError

    for failure in failures:
        if isinstance(failure, _ServerExit):
            raise SystemExit(failure.code)
        if failure is not None:
            raise failure


async def serve(host: str, port: int, static_dir: Path | None, allow_hosts: Iterable[str] = ()) -> None:
    paths = DataPaths.default()
    host_config = load_host_config(paths)
    snapshot_config = (
        host_config.snapshot if host_config.snapshot is not None and host_config.snapshot.enabled else None
    )
    snapshot_secret: SecretToken | None = None
    snapshot_hosts: frozenset[str] = frozenset()
    if snapshot_config is not None:
        if snapshot_config.port == port:
            raise HostConfigError(f"snapshot.port ({snapshot_config.port}) must differ from the main API port ({port})")
        snapshot_secret = resolve_snapshot_token(snapshot_config, paths=paths)
        snapshot_hosts = snapshot_allowed_hosts(snapshot_config)

    # Always drop snapshot secret env vars from this process once preflight finishes (even when disabled).
    for env_name in SNAPSHOT_SECRET_ENV_VARS:
        os.environ.pop(env_name, None)

    url, allowed_hosts = server_endpoint(host, port, allow_hosts)
    ready_event = asyncio.Event()
    runtime, app = build_app(
        paths,
        static_dir,
        url,
        allowed_hosts,
        host_config=host_config,
        ready_event=ready_event,
    )
    main_config = uvicorn.Config(app, host=host, port=port, log_level="info", ws="websockets", lifespan="on")
    try:
        if snapshot_config is not None and snapshot_secret is not None:
            snapshot_app = create_snapshot_app(
                runtime,
                bearer_token=snapshot_secret,
                allowed_hosts=snapshot_hosts,
                ready=ready_event,
            )
            snapshot_uvicorn_config = uvicorn.Config(
                snapshot_app,
                host=snapshot_config.host,
                port=snapshot_config.port,
                log_level="warning",
                access_log=False,
                proxy_headers=False,
                server_header=False,
                timeout_graceful_shutdown=int(_SNAPSHOT_SHUTDOWN_GRACE_S),
                ws="websockets",
                lifespan="off",
            )
            snapshot_server = _SnapshotServer(snapshot_uvicorn_config)
            main_server = _CoordinatedMainServer(main_config, peer=snapshot_server)
            await _serve_dual(main_server, snapshot_server)
        else:
            server = uvicorn.Server(main_config)
            await server.serve()
    finally:
        with contextlib.suppress(FileNotFoundError):
            paths.server_file.unlink()


def _host_name(text: str) -> str:
    try:
        return parse_host_name(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="forge_dashboard.server", description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="address to bind; anything but loopback needs --allow-host")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        type=_host_name,
        metavar="NAME",
        help="host name or IP address clients reach the API by (repeatable); loopback names are always served",
    )
    parser.add_argument("--static", type=Path, default=DEFAULT_STATIC, help="built UI directory")
    parser.add_argument("--no-static", action="store_true", help="serve only the API (the dev server serves the UI)")
    args = parser.parse_args(argv)
    if not is_loopback_host(args.host) and not args.allow_host:
        parser.error(
            f"--host {args.host!r} exposes the API, which runs code on this machine, beyond this computer; "
            "name every host name clients will use with --allow-host to confirm"
        )
    static = None if args.no_static or not args.static.is_dir() else args.static
    try:
        asyncio.run(serve(args.host, args.port, static, args.allow_host))
    except HostConfigError as error:
        raise SystemExit(f"error: {error}") from error
    return 0


if __name__ == "__main__":
    sys.exit(main())
