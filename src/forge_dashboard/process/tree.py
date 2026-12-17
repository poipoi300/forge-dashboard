"""The one place that starts operating-system processes.

Every subprocess the dashboard runs, from a one-shot `git status` to a
supervised dev server, goes through this module so that each one owns its
whole process tree. Package-manager wrappers (`uv run`, `bun run`) exit and
leave the real server behind, so a PID alone is not enough:

- Windows: the child starts suspended in a new process group, is assigned to
  a kill-on-close Job Object, then resumed. CTRL_BREAK reaches the group for a
  graceful stop; the job kills every member on force or on dashboard exit.
- POSIX: the child starts a new session, and the whole group is signalled.

Stops are staged: a graceful signal, a grace period, then a forced kill of
everything still standing, re-enumerating the tree after the graceful phase.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from forge_dashboard.core.host_config import SNAPSHOT_SECRET_ENV_VARS

if sys.platform == "win32":
    from forge_dashboard.process.winjob import JobObject

IS_WINDOWS = sys.platform == "win32"
DEFAULT_GRACE_S = 8.0
# Win32 CREATE_SUSPENDED; the subprocess module does not export it.
_CREATE_SUSPENDED = 0x00000004
# Per-line ceiling for streamed stdout/stderr (handles multi-megabyte JSONL records without StreamReader's 64 KiB cap).
MAX_STREAM_LINE_BYTES = 16 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

# Exact names for command lookup, user config and caches, temporary files, and locale.
_RUNTIME_ENV = (
    "PATH",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "PRE_COMMIT_HOME",
    "TMP",
    "TEMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
)

StageReporter = Callable[[str], None]


class ExecutableNotFoundError(FileNotFoundError):
    """argv[0] does not resolve on PATH."""

    def __init__(self, executable: str) -> None:
        super().__init__(f"{executable!r} is not on PATH")
        self.executable = executable


def resolve_executable(executable: str, env: Mapping[str, str] | None = None) -> str:
    """Resolve argv[0] on PATH, honouring PATHEXT on Windows.

    Raises:
        ExecutableNotFoundError: when nothing on PATH matches.
    """
    search_path = (env or os.environ).get("PATH")
    resolved = shutil.which(executable, path=search_path)
    if resolved is None:
        raise ExecutableNotFoundError(executable)
    return resolved


def inherited_env() -> dict[str, str]:
    """Current process environment with dashboard-internal secrets stripped."""
    return {name: value for name, value in os.environ.items() if name not in SNAPSHOT_SECRET_ENV_VARS}


def child_env(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a child: ours (minus dashboard secrets), unbuffered Python output, then overrides."""
    return {**inherited_env(), "PYTHONUNBUFFERED": "1", **(overrides or {})}


def minimal_env(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Allowlist inherited runtime settings and add values explicitly supplied by the caller."""
    inherited = {name: os.environ[name] for name in _RUNTIME_ENV if name in os.environ}
    return {**inherited, "PYTHONUNBUFFERED": "1", **(overrides or {})}


@dataclass
class OwnedProcess:
    """A running child that owns its whole tree."""

    process: asyncio.subprocess.Process
    argv: tuple[str, ...]
    started_monotonic: float = field(default_factory=time.monotonic)
    _job: object | None = None

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def returncode(self) -> int | None:
        return self.process.returncode

    def is_alive(self) -> bool:
        return self.process.returncode is None

    def tree_pids(self) -> set[int]:
        """PIDs of the child and every live descendant, including orphaned grandchildren on Windows."""
        return set(self._tree_processes())

    def _tree_processes(self) -> dict[int, psutil.Process]:
        """The child and every live descendant, by pid.

        A `psutil.Process` captured here keeps the creation time it saw, so it
        goes on naming that process after the OS reuses its pid; acting on a
        bare pid later could hit a stranger.
        """
        processes: dict[int, psutil.Process] = {}
        job_pids: set[int] = set()
        if sys.platform == "win32" and isinstance(self._job, JobObject):
            with contextlib.suppress(OSError, RuntimeError):
                job_pids = self._job.pids()
        with contextlib.suppress(psutil.Error):
            root = psutil.Process(self.pid)
            processes[root.pid] = root
            for child in root.children(recursive=True):
                processes[child.pid] = child
        for pid in job_pids - processes.keys():
            with contextlib.suppress(psutil.Error):
                processes[pid] = psutil.Process(pid)
        return processes

    async def lines(self, *, max_line_bytes: int = MAX_STREAM_LINE_BYTES) -> AsyncIterator[str]:
        """Yield merged output lines until the child closes its stream; ANSI colours are kept.

        Reads in chunks instead of `StreamReader.readline()` so lines larger than asyncio's
        64 KiB limit (common for structured provider JSONL events) never raise `ValueError`.
        Lines exceeding `max_line_bytes` are bounded and truncated safely at the next newline.
        """
        stream = self.process.stdout
        if stream is None:
            return
        buffer = bytearray()
        dropping_oversize = False
        while True:
            chunk = await stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                if buffer and not dropping_oversize:
                    yield _bounded_line(buffer, max_line_bytes)
                return
            cursor = 0
            while cursor < len(chunk):
                newline = chunk.find(b"\n", cursor)
                if dropping_oversize:
                    if newline == -1:
                        break
                    dropping_oversize = False
                    cursor = newline + 1
                    continue
                # The limit counts the line without its `\r\n`; one byte more is kept, since it may be the `\r`.
                room = max(0, max_line_bytes + 1 - len(buffer))
                end = len(chunk) if newline == -1 else newline
                cut = end - cursor > room
                buffer.extend(chunk[cursor : cursor + min(end - cursor, room)])
                if newline == -1 and not cut:
                    break
                yield _bounded_line(buffer, max_line_bytes, cut=cut)
                buffer.clear()
                if newline == -1:
                    dropping_oversize = True
                    break
                cursor = newline + 1

    async def wait(self) -> int:
        code = await self.process.wait()
        self._release_job()
        return code

    async def stop(self, grace_s: float = DEFAULT_GRACE_S, on_stage: StageReporter | None = None) -> None:
        """Stop the tree: graceful signal, wait, re-enumerate, force-kill survivors.

        Cancelling a stop (a shutdown deadline) still force-kills the tree
        before the cancellation propagates, so no child outlives it.
        """
        report = on_stage or (lambda _message: None)
        known = self._tree_processes()
        if not self._survivors(known) and not self._group_alive():
            self._release_job()
            return
        try:
            if _send_graceful(self.pid):
                report(f"sent a graceful stop signal; waiting up to {grace_s:.0f}s")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.process.wait(), timeout=grace_s)
        except asyncio.CancelledError:
            await asyncio.shield(self._force_kill({**self._tree_processes(), **known}, grace_s))
            raise
        known = {**self._tree_processes(), **known}
        if not self._survivors(known) and not self._group_alive():
            report("stopped cleanly")
            self._release_job()
            return
        report("graceful stop did not finish in time; killing the process tree")
        await self._force_kill(known, grace_s)
        report("process tree killed" if not self._survivors(known) and not self.is_alive() else "kill not confirmed")

    async def kill(self) -> None:
        """Kill the tree immediately, without the graceful phase."""
        await self._force_kill(self._tree_processes(), DEFAULT_GRACE_S)

    async def _force_kill(self, known: Mapping[int, psutil.Process], grace_s: float) -> None:
        if sys.platform == "win32" and isinstance(self._job, JobObject):
            with contextlib.suppress(OSError, RuntimeError):
                self._job.terminate()
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.pid, signal.SIGKILL)
        survivors = self._survivors(known)
        for process in survivors:
            with contextlib.suppress(psutil.Error):
                process.kill()
        await asyncio.to_thread(psutil.wait_procs, survivors, timeout=grace_s)
        if self.is_alive():
            with contextlib.suppress(ProcessLookupError):
                self.process.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.process.wait(), timeout=grace_s)
        self._release_job()

    def _group_alive(self) -> bool:
        """POSIX: whether any member of the child's process group survives (orphans included).

        On Windows the Job Object membership already covers orphans via `tree_pids`.
        """
        if sys.platform == "win32":
            return False
        try:
            os.killpg(self.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    def _survivors(self, known: Mapping[int, psutil.Process]) -> list[psutil.Process]:
        """The still-running members of `known`; a process whose pid was reused is not one."""
        candidates = dict(known)
        if self.is_alive() and self.pid not in candidates:
            with contextlib.suppress(psutil.Error):
                candidates[self.pid] = psutil.Process(self.pid)
        alive: list[psutil.Process] = []
        for process in candidates.values():
            with contextlib.suppress(psutil.Error):
                if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                    alive.append(process)
        return alive

    def _release_job(self) -> None:
        if sys.platform == "win32" and isinstance(self._job, JobObject):
            self._job.close()
        self._job = None


def _send_graceful(pid: int) -> bool:
    """Deliver the platform's polite stop: CTRL_BREAK to the group on Windows, SIGTERM to the group on POSIX."""
    try:
        if sys.platform == "win32":
            os.kill(pid, signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(pid, signal.SIGTERM)
    except (OSError, ValueError):
        return False
    return True


async def spawn(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str] | None = None,
    *,
    stdin: bytes | None = None,
    merge_stderr: bool = True,
    pass_fds: tuple[int, ...] = (),
) -> OwnedProcess:
    """Start `argv` owning its tree.

    Cancellation-safe: if the caller is cancelled while the child is being
    created, the child is still created, then killed, so nothing leaks.

    Args:
        argv: Command; argv[0] is resolved on PATH (with PATHEXT on Windows).
        cwd: Working directory.
        env: Full child environment (see `child_env`); None inherits ours.
        stdin: Bytes written to the child's stdin before it is closed; None
            gives the child an empty stdin.
        merge_stderr: Merge stderr into stdout (logs) or keep it separate.
        pass_fds: POSIX descriptors the child must retain across exec.

    Raises:
        ExecutableNotFoundError: when argv[0] does not resolve.
    """
    owned = await _start_owned(
        argv, cwd, env, pipe_stdin=stdin is not None, merge_stderr=merge_stderr, pass_fds=pass_fds
    )
    try:
        await _send_stdin(owned.process, stdin)
    except BaseException:
        await owned.kill()
        raise
    return owned


async def _start_owned(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str] | None,
    *,
    pipe_stdin: bool,
    merge_stderr: bool,
    pass_fds: tuple[int, ...],
) -> OwnedProcess:
    creation = asyncio.create_task(
        _spawn_owned(argv, cwd, env, pipe_stdin=pipe_stdin, merge_stderr=merge_stderr, pass_fds=pass_fds)
    )
    try:
        return await asyncio.shield(creation)
    except asyncio.CancelledError:
        owned = await creation
        await owned.kill()
        raise


async def _spawn_owned(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str] | None,
    *,
    pipe_stdin: bool,
    merge_stderr: bool,
    pass_fds: tuple[int, ...],
) -> OwnedProcess:
    executable = resolve_executable(argv[0], env)
    command = (executable, *argv[1:])
    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=str(cwd),
        env=dict(env) if env is not None else inherited_env(),
        stdin=asyncio.subprocess.PIPE if pipe_stdin else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
        creationflags=creation_flags,
        start_new_session=sys.platform != "win32",
        pass_fds=pass_fds,
    )
    owned = OwnedProcess(process=process, argv=tuple(argv))
    if sys.platform == "win32":
        job = JobObject()
        try:
            job.assign(process.pid)
        except OSError:
            job.close()
            psutil.Process(process.pid).resume()
            await owned.kill()
            raise
        owned._job = job
        psutil.Process(process.pid).resume()
    return owned


def _bounded_line(raw: bytearray, max_line_bytes: int, *, cut: bool = False) -> str:
    """One output line without its CRLF ending, cut to `max_line_bytes` with a marker when longer.

    `cut` says bytes past `raw` were already dropped, so its last byte is no line ending.
    """
    line = bytes(raw) if cut else bytes(raw).removesuffix(b"\r")
    if cut or len(line) > max_line_bytes:
        return f"{line[:max_line_bytes].decode('utf-8', errors='replace').rstrip('\r')} [line truncated]"
    return line.decode("utf-8", errors="replace")


async def _send_stdin(process: asyncio.subprocess.Process, stdin: bytes | None) -> None:
    if stdin is None or process.stdin is None:
        return
    # A command can exit before it reads all its input; its exit status reports the failure, not the broken pipe.
    try:
        with contextlib.suppress(ConnectionError, OSError):
            process.stdin.write(stdin)
            await process.stdin.drain()
    finally:
        with contextlib.suppress(OSError):
            process.stdin.close()


@dataclass(frozen=True)
class CompletedRun:
    """Outcome of a run-to-completion command."""

    argv: tuple[str, ...]
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


async def run(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str] | None = None,
    *,
    timeout_s: float | None = None,
    stdin: bytes | None = None,
    output_limit: int | None = None,
    pass_fds: tuple[int, ...] = (),
    stdout_errors: str = "replace",
) -> CompletedRun:
    """Run a command to completion with separate stdout and stderr.

    A timeout kills the whole tree and is reported, not raised. Cancellation
    kills the tree and re-raises.

    Raises:
        ExecutableNotFoundError: when argv[0] does not resolve.
    """
    started = time.monotonic()
    owned = await _start_owned(argv, cwd, env, pipe_stdin=stdin is not None, merge_stderr=False, pass_fds=pass_fds)

    async def communicate_all() -> tuple[bytes, bytes]:
        _, outputs = await asyncio.gather(_send_stdin(owned.process, stdin), _read_both(owned.process, output_limit))
        return outputs

    communicate = asyncio.ensure_future(communicate_all())
    timed_out = False
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communicate), timeout=timeout_s)
    except TimeoutError:
        timed_out = True
        await owned.kill()
        stdout, stderr = await communicate
    except BaseException:
        communicate.cancel()
        await owned.kill()
        with contextlib.suppress(BaseException):
            await communicate
        raise
    code = await owned.wait()
    return CompletedRun(
        argv=tuple(argv),
        exit_code=None if timed_out else code,
        stdout=stdout.decode("utf-8", errors=stdout_errors),
        stderr=stderr.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        duration_s=time.monotonic() - started,
    )


async def _read_both(process: asyncio.subprocess.Process, limit: int | None) -> tuple[bytes, bytes]:
    async def drain(stream: asyncio.StreamReader | None) -> bytes:
        if stream is None:
            return b""
        if limit is None:
            return await stream.read()
        captured = bytearray()
        while chunk := await stream.read(65536):
            captured.extend(chunk[: limit + 1 - len(captured)])
        if len(captured) > limit:
            return bytes(captured[:limit]) + b"\n[output truncated]\n"
        return bytes(captured)

    stdout, stderr = await asyncio.gather(drain(process.stdout), drain(process.stderr))
    return stdout, stderr


async def stream(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str] | None,
    on_line: Callable[[str], None],
    *,
    timeout_s: float | None = None,
    stdin: bytes | None = None,
    pass_fds: tuple[int, ...] = (),
) -> CompletedRun:
    """Run a command to completion, delivering merged output lines as they arrive.

    The returned `stdout` holds the full merged output; `stderr` is empty.
    """
    started = time.monotonic()
    owned = await _start_owned(argv, cwd, env, pipe_stdin=stdin is not None, merge_stderr=True, pass_fds=pass_fds)
    collected: list[str] = []

    async def pump() -> int:
        async for line in owned.lines():
            collected.append(line)
            on_line(line)
        return await owned.wait()

    pump_task = asyncio.create_task(pump())
    stdin_task = asyncio.create_task(_send_stdin(owned.process, stdin))
    timed_out = False
    code: int | None = None
    try:
        code, _ = await asyncio.wait_for(asyncio.gather(pump_task, stdin_task), timeout=timeout_s)
    except TimeoutError:
        timed_out = True
        await owned.kill()  # waits a bounded grace for the child to exit; the run reports no exit code
        code = None
    except BaseException:
        await owned.kill()
        raise
    finally:
        for task in (pump_task, stdin_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(pump_task, stdin_task, return_exceptions=True)
    return CompletedRun(
        argv=tuple(argv),
        exit_code=code,
        stdout="\n".join(collected),
        stderr="",
        timed_out=timed_out,
        duration_s=time.monotonic() - started,
    )


def launch_detached(argv: Sequence[str], cwd: Path) -> int:
    """Start a GUI or terminal program the user keeps after the dashboard exits (editor, file manager).

    Unlike `spawn`, the child gets no Job Object and its own process group or
    session, so stopping the dashboard never closes the user's editor.

    Returns:
        The child's pid.

    Raises:
        ExecutableNotFoundError: when argv[0] does not resolve.
    """
    executable = resolve_executable(argv[0])
    detached_env = inherited_env()
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        process = subprocess.Popen(
            [executable, *argv[1:]],
            cwd=cwd,
            env=detached_env,
            creationflags=flags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    else:
        process = subprocess.Popen(
            [executable, *argv[1:]],
            cwd=cwd,
            env=detached_env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    return process.pid
