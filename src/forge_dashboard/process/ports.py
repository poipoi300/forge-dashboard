"""Port freeness, allocation, and listener ownership.

A port is free only when the OS listener table shows no listener on it, on any
address or IP family. A bind probe alone is not proof: on Windows a loopback
bind succeeds next to another process's `0.0.0.0` listener, and the new
service then silently shadows it. Allocation therefore checks the table first
and confirms with a wildcard bind (never with SO_REUSEADDR).
"""

from __future__ import annotations

import contextlib
import os
import socket
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import psutil

# PIDs that must never be killed to free a port: the System Idle Process and System on Windows.
_SYSTEM_PIDS = frozenset({0, 4})
# `PortHolder.create_time` of a process the OS refused to describe: its identity cannot be verified.
UNVERIFIABLE_CREATE_TIME = 0.0
_CONNECT_TIMEOUT_S = 0.5


@dataclass(frozen=True)
class Listener:
    """One TCP listening socket and the process behind it."""

    port: int
    address: str
    pid: int | None


@dataclass(frozen=True)
class PortHolder:
    """A process listening on a port, with what identifies it."""

    port: int
    pid: int
    name: str
    cmdline: tuple[str, ...]
    cwd: str | None
    create_time: float

    @property
    def verifiable(self) -> bool:
        """Whether `(pid, create_time)` identifies one process for good; a bare pid may be reused."""
        return self.create_time != UNVERIFIABLE_CREATE_TIME

    def lives_inside(self, root: Path) -> bool:
        """Whether the holder's cwd or any cmdline path lies inside `root`."""
        candidates = [self.cwd, *self.cmdline] if self.cwd else list(self.cmdline)
        return any(path_is_within(candidate, root) for candidate in candidates if candidate)


def path_is_within(candidate: str, root: Path) -> bool:
    """Whether an absolute path lies inside `root`; relative fragments (flags, bare names) never match.

    Relative candidates are rejected rather than resolved: resolving `-k` or
    `RPCSS` against the dashboard's own cwd would attribute unrelated
    processes to whichever project the dashboard happens to run from.
    """
    path = Path(candidate)
    if not path.is_absolute():
        return False
    try:
        resolved = path.resolve()
    except (OSError, ValueError):
        return False
    resolved_root = root.resolve()
    return resolved == resolved_root or resolved_root in resolved.parents


def _system_listeners() -> list[Listener] | None:
    """The OS-wide listener table, or None when the OS withholds it (macOS without root)."""
    try:
        connections = psutil.net_connections(kind="tcp")
    except psutil.AccessDenied:
        return None
    return [
        Listener(port=connection.laddr.port, address=connection.laddr.ip, pid=connection.pid)
        for connection in connections
        if connection.status == psutil.CONN_LISTEN and connection.laddr
    ]


def _process_listeners() -> list[Listener]:
    """Listeners of every process we may inspect, for when the OS-wide table is withheld.

    Sockets of other users' processes stay invisible.
    """
    found: list[Listener] = []
    for process in psutil.process_iter():
        try:
            connections = process.net_connections(kind="tcp")
        except psutil.Error:  # gone since the iteration began, or not ours to inspect
            continue
        found.extend(
            Listener(port=connection.laddr.port, address=connection.laddr.ip, pid=process.pid)
            for connection in connections
            if connection.status == psutil.CONN_LISTEN and connection.laddr
        )
    return found


def _accepts_connections(port: int) -> bool:
    """Whether something answers a loopback connect on `port`."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=_CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def listeners() -> list[Listener]:
    """Every TCP socket in LISTEN state, on every address family.

    When the OS withholds the system-wide table, only the sockets of processes
    we may inspect are listed; `port_has_listener` covers the rest with a
    connect probe.
    """
    table = _system_listeners()
    return table if table is not None else _process_listeners()


def port_has_listener(port: int) -> bool:
    """True if any process listens on `port` on any address, IPv4 or IPv6.

    Without the system-wide table, a loopback connect probe also catches
    listeners of processes we cannot inspect (those bound only to another
    interface stay invisible).
    """
    table = _system_listeners()
    if table is not None:
        return any(listener.port == port for listener in table)
    return any(listener.port == port for listener in _process_listeners()) or _accepts_connections(port)


def _wildcard_bind_succeeds(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            return False
        return True


def port_is_free(port: int, reserved: Collection[int] = ()) -> bool:
    """Whether nothing listens on `port` and a wildcard bind succeeds."""
    return port not in reserved and not port_has_listener(port) and _wildcard_bind_succeeds(port)


def allocate_port(preferred: int | None, reserved: Collection[int] = ()) -> int:
    """Return a free port, trying `preferred` first.

    The probe closes before the service binds, so a race is possible; callers
    treat a bind failure at start as retryable and allocate again.

    Args:
        preferred: Port to try first so URLs stay stable across runs.
        reserved: Ports that must not be handed out (other software's, or
            already allocated to a sibling that has not bound yet).
    """
    if preferred is not None and port_is_free(preferred, reserved):
        return preferred
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("0.0.0.0", 0))
            candidate: int = probe.getsockname()[1]
        if candidate not in reserved and not port_has_listener(candidate):
            return candidate


def holders(ports: Iterable[int]) -> list[PortHolder]:
    """Describe every process listening on any of `ports`, one entry per (port, pid)."""
    wanted = set(ports)
    found: dict[tuple[int, int], PortHolder] = {}
    for listener in listeners():
        if listener.port not in wanted or listener.pid is None or (listener.port, listener.pid) in found:
            continue
        holder = describe(listener.pid, listener.port)
        if holder is not None:
            found[(listener.port, listener.pid)] = holder
    return list(found.values())


def describe(pid: int, port: int) -> PortHolder | None:
    """Snapshot a listening process, or None when it vanished or is inaccessible."""
    try:
        process = psutil.Process(pid)
        with process.oneshot():
            cwd: str | None
            try:
                cwd = process.cwd()
            except (psutil.AccessDenied, OSError):
                cwd = None
            try:
                cmdline = tuple(process.cmdline())
            except (psutil.AccessDenied, OSError):
                cmdline = ()
            return PortHolder(
                port=port, pid=pid, name=process.name(), cmdline=cmdline, cwd=cwd, create_time=process.create_time()
            )
    except psutil.NoSuchProcess:
        return None
    except psutil.AccessDenied:
        return PortHolder(port=port, pid=pid, name="?", cmdline=(), cwd=None, create_time=UNVERIFIABLE_CREATE_TIME)


def create_times(pids: Iterable[int]) -> dict[int, float]:
    """Creation time of each given pid that is running and inspectable.

    A bare pid can be reused by another process; the `(pid, create_time)` pair cannot.
    """
    found: dict[int, float] = {}
    for pid in pids:
        with contextlib.suppress(psutil.Error):
            found[pid] = psutil.Process(pid).create_time()
    return found


def still_running(identities: Mapping[int, float]) -> dict[int, float]:
    """The `(pid, create_time)` pairs that still name a running process."""
    current = create_times(identities)
    return {pid: created for pid, created in identities.items() if current.get(pid) == created}


def protected_pids() -> set[int]:
    """PIDs never to kill when reclaiming a port: system PIDs, us, and our ancestors."""
    protected = set(_SYSTEM_PIDS) | {os.getpid()}
    with contextlib.suppress(psutil.Error):
        protected |= {parent.pid for parent in psutil.Process().parents()}
    return protected


def reclaim(holder: PortHolder, timeout_s: float = 3.0) -> bool:
    """Terminate, then kill, the holder and its tree, verifying create_time against PID reuse.

    Returns:
        Whether the holder is gone.

    Raises:
        PermissionError: when the holder is a protected PID, or its identity cannot be verified.
    """
    if holder.pid in protected_pids():
        raise PermissionError(f"refusing to kill protected process {holder.pid} ({holder.name})")
    if not holder.verifiable:
        raise PermissionError(f"cannot verify process {holder.pid} ({holder.name}): access denied")
    try:
        process = psutil.Process(holder.pid)
        if process.create_time() != holder.create_time:
            return True  # the PID now names a different process; ours is already gone
        tree = [*process.children(recursive=True), process]
    except psutil.NoSuchProcess:
        return True
    for member in tree:
        with contextlib.suppress(psutil.NoSuchProcess):
            member.terminate()
    _gone, alive = psutil.wait_procs(tree, timeout=timeout_s)
    for member in alive:
        with contextlib.suppress(psutil.NoSuchProcess):
            member.kill()
    _gone, alive = psutil.wait_procs(alive, timeout=timeout_s)
    return not alive
