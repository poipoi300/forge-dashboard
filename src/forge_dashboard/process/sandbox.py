"""Bubblewrap boundary for commands that can execute untrusted project code."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from forge_dashboard.core.service import ActionError
from forge_dashboard.process import tree

WORKSPACE = Path("/workspace")
PROMPT = Path("/run/forge-prompt.md")
_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/tmp/home", "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"}


@dataclass(frozen=True)
class Sandbox:
    executable: str

    @classmethod
    async def require(cls) -> Sandbox:
        """Require a working Linux namespace boundary before creating an untrusted job."""
        executable = shutil.which("bwrap") if sys.platform == "linux" else None
        if executable is None:
            raise ActionError("Issue delegation requires Bubblewrap on Linux", status=409)
        sandbox = cls(str(Path(executable).resolve()))
        try:
            probe = await tree.run([*sandbox._profile(), "--", "/usr/bin/true"], Path("/"), {}, timeout_s=5)
        except OSError as error:
            raise ActionError("Could not start Bubblewrap for issue delegation", status=409) from error
        if not probe.ok:
            raise ActionError("Bubblewrap could not create the namespaces required for issue delegation", status=409)
        return sandbox

    def _profile(self) -> list[str]:
        argv = [
            self.executable,
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--ro-bind",
            "/usr",
            "/usr",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--dir",
            "/tmp/home",
            "--dir",
            "/run",
        ]
        for name in ("bin", "sbin", "lib", "lib64", "lib32"):
            path = Path("/") / name
            if path.is_symlink():
                argv.extend(("--symlink", str(path.readlink()), str(path)))
            elif path.is_dir():
                argv.extend(("--ro-bind", str(path), str(path)))
        return argv

    def command(
        self,
        worktree: Path,
        argv: Sequence[str],
        *,
        cwd: Path = WORKSPACE,
        env: Mapping[str, str] | None = None,
        read_only: Mapping[Path, Path] | None = None,
        writable_workspace: bool = True,
        sync_fd: int | None = None,
    ) -> list[str]:
        """Bind the worktree at a fixed path, hiding its link to the user's Git directory."""
        command = [
            *self._profile(),
            "--bind" if writable_workspace else "--ro-bind",
            str(worktree),
            str(WORKSPACE),
            "--ro-bind",
            "/dev/null",
            str(WORKSPACE / ".git"),
            "--chdir",
            str(cwd),
        ]
        for source, target in (read_only or {}).items():
            command.extend(("--ro-bind", str(source), str(target)))
        for key, value in {**(env or {}), **_ENV}.items():
            command.extend(("--setenv", key, value))
        if sync_fd is not None:
            command.extend(("--sync-fd", str(sync_fd)))
        return [*command, "--remount-ro", "/", "--", *argv]

    async def read_worktree_file(self, worktree: Path, relative: str, *, max_bytes: int) -> str | None:
        """Read a bounded regular file without resolving a project symlink on the host."""
        path = str(WORKSPACE / relative)
        command = self.command(
            worktree,
            ["/bin/sh", "-c", 'test -f "$1" && head -c "$2" -- "$1"', "read-worktree-file", path, str(max_bytes + 1)],
        )
        result = await tree.run(command, Path("/"), {}, timeout_s=5)
        if not result.ok or len(result.stdout.encode()) > max_bytes:
            return None
        return result.stdout
