"""Reading and writing a repository's files without ever following a symlink.

A repository the dashboard manages can commit any of its files as a symlink to
somewhere else on the machine. Following one reads or overwrites bytes that
live outside the isolated worktree, so every file whose content comes from a
repository goes through this module.

Platform behaviour: where the platform has `O_NOFOLLOW` (POSIX), opening a
symlink fails in the kernel, which closes the window between checking and
opening. Where it does not (Windows), new writes use `CreateFileW` with
`CREATE_NEW` and `FILE_FLAG_OPEN_REPARSE_POINT` so a swapped-in dangling symlink
never creates an external file, and existing opens are bracketed instead: a
`is_symlink()` check immediately before it and an identity check of the opened
descriptor against `lstat` immediately after it, so a link swapped in during the
open is still refused. Writes never truncate before that verification.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

# Where the platform has it, opening a symlink fails instead of following it, closing the check-then-open race.
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# Avoid blocking on FIFOs when opening before regular-file verification.
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
# What `open(O_NOFOLLOW)` reports for a symlink: ELOOP on Linux and macOS, EMLINK on FreeBSD.
_SYMLINK_ERRNOS = frozenset(code for code in (errno.ELOOP, getattr(errno, "EMLINK", None)) if code is not None)
# Win32 CreateFileW flags so exclusive file creation refuses symlinks instead of creating dangling targets.
_WIN_GENERIC_WRITE = 0x40000000
_WIN_FILE_READ_ATTRIBUTES = 0x00000080
_WIN_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_WIN_CREATE_NEW = 1
_WIN_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_O_BINARY = getattr(os, "O_BINARY", 0)
_WIN_O_NOINHERIT = getattr(os, "O_NOINHERIT", 0)


class SymlinkRefused(Exception):
    """The path is (or was swapped for) a symlink, so it was not opened."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is a symlink")
        self.path = path


def has_symlink_component(root: Path, relative: Path) -> bool:
    """Whether `relative` or any intermediate component under `root` is a symlink."""
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def worktree_symlinks(worktree: Path) -> list[str]:
    """Repo-relative POSIX paths of every symlink in a fresh `worktree`, skipping only `.git`."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(worktree, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            if name == ".git":
                continue
            entry = current / name
            if entry.is_symlink():
                found.append(entry.relative_to(worktree).as_posix())
            else:
                kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            if name == ".git":
                continue
            entry = current / name
            if entry.is_symlink():
                found.append(entry.relative_to(worktree).as_posix())
    return found


def _lstat_mode(path: Path) -> int | None:
    try:
        return os.lstat(path).st_mode
    except FileNotFoundError:
        return None


def _open_no_follow(path: Path, flags: int, mode: int = 0o666) -> int:
    """Open `path` without following a symlink at its last component and return the descriptor.

    Raises:
        SymlinkRefused: when `path` is a symlink, dangling ones included, or became one while opening.
        OSError: for every other failure to open.
    """
    if path.is_symlink():
        raise SymlinkRefused(path)
    try:
        descriptor = os.open(path, flags | NOFOLLOW, mode)
    except OSError as error:
        if error.errno in _SYMLINK_ERRNOS or (not NOFOLLOW and path.is_symlink()):
            raise SymlinkRefused(path) from error
        raise
    if NOFOLLOW:
        return descriptor
    try:
        if not os.path.samestat(os.fstat(descriptor), os.lstat(path)):
            raise SymlinkRefused(path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _verified_regular(descriptor: int) -> bool:
    """Whether the descriptor is a regular file; closes it when it is not or when checking fails."""
    try:
        regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
    except BaseException:
        os.close(descriptor)
        raise
    if not regular:
        os.close(descriptor)
    return regular


def read_text(path: Path, *, errors: str = "strict", max_bytes: int | None = None) -> str | None:
    """The file's UTF-8 text, or None when it is absent or not a regular file (a directory or FIFO, say).

    Raises:
        SymlinkRefused: when `path` is a symlink.
        UnicodeDecodeError: when the file is not UTF-8 and `errors="strict"`.
        ValueError: when the file exceeds `max_bytes`.
        OSError: for any other failure to read it.
    """
    if path.is_symlink():
        raise SymlinkRefused(path)
    mode = _lstat_mode(path)
    if mode is None:
        return None
    # Skip non-regular, non-symlink paths before os.open so FIFOs do not block and Windows dirs do not raise EACCES;
    # symlinks still proceed to `_open_no_follow` so the kernel O_NOFOLLOW path handles check-then-open races.
    if not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
        return None
    try:
        descriptor = _open_no_follow(path, os.O_RDONLY | NONBLOCK)
    except FileNotFoundError:
        return None
    if not _verified_regular(descriptor):
        return None
    if max_bytes is not None:
        with os.fdopen(descriptor, "rb") as handle:
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("File exceeds the read limit")
        return raw.decode("utf-8", errors)
    with os.fdopen(descriptor, encoding="utf-8", errors=errors) as handle:
        return handle.read()


@dataclass(frozen=True)
class _Win32CreateAPI:
    create_file: Callable[[str, int, int, None, int, int, None], int | None]
    open_osfhandle: Callable[[int, int], int]
    close_handle: Callable[[int], int]
    get_last_error: Callable[[], int]
    win_error: Callable[[int], OSError]


def _bind_win32_create_api(
    kernel32: Any,
    open_osfhandle: Callable[[int, int], int],
    get_last_error: Callable[[], int],
    win_error: Callable[[int], OSError],
) -> _Win32CreateAPI:
    kernel32.CreateFileW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    return _Win32CreateAPI(
        create_file=kernel32.CreateFileW,
        open_osfhandle=open_osfhandle,
        close_handle=kernel32.CloseHandle,
        get_last_error=get_last_error,
        win_error=win_error,
    )


@lru_cache(maxsize=1)
def _win32_create_api() -> _Win32CreateAPI:
    if sys.platform != "win32":
        raise RuntimeError("Win32 CreateFileW is only available on Windows")
    import msvcrt

    return _bind_win32_create_api(
        ctypes.WinDLL("kernel32", use_last_error=True),
        msvcrt.open_osfhandle,
        ctypes.get_last_error,
        ctypes.WinError,
    )


def _win32_create_new_no_follow(path: Path, api: _Win32CreateAPI | None = None) -> int:
    """Create a new regular file on Windows without following a reparse point at the final component."""
    win32 = api or _win32_create_api()
    handle = win32.create_file(
        os.fspath(path),
        _WIN_GENERIC_WRITE | _WIN_FILE_READ_ATTRIBUTES,
        _WIN_FILE_SHARE_ALL,
        None,
        _WIN_CREATE_NEW,
        _WIN_FILE_ATTRIBUTE_NORMAL | _WIN_FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == _WIN_INVALID_HANDLE_VALUE:
        raise win32.win_error(win32.get_last_error())
    try:
        return win32.open_osfhandle(handle, _WIN_O_BINARY | _WIN_O_NOINHERIT)
    except BaseException:
        win32.close_handle(handle)
        raise


def _create_new_no_follow(path: Path) -> int:
    """Atomically create a new regular file without following a symlink (dangling ones included)."""
    if sys.platform == "win32":
        return _win32_create_new_no_follow(path)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NONBLOCK, 0o666)


def _open_for_write(path: Path) -> int:
    if NOFOLLOW:
        return _open_no_follow(path, os.O_WRONLY | os.O_CREAT | NONBLOCK)
    if path.is_symlink():
        raise SymlinkRefused(path)
    # Without O_NOFOLLOW, try exclusive creation first so a swapped dangling symlink cannot create an external target.
    try:
        return _create_new_no_follow(path)
    except FileExistsError:
        pass
    except OSError as error:
        if path.is_symlink():
            raise SymlinkRefused(path) from error
        raise
    return _open_no_follow(path, os.O_WRONLY | NONBLOCK)


def write_text(path: Path, text: str) -> None:
    """Create or replace a regular file with LF newlines.

    Raises:
        SymlinkRefused: when `path` is a symlink.
        OSError: when it exists as something other than a regular file, or cannot be written.
    """
    if path.is_symlink():
        raise SymlinkRefused(path)
    mode = _lstat_mode(path)
    if mode is not None and not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", str(path))
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    # Truncation waits until the descriptor is verified: opening with O_TRUNC would empty a swapped-in target.
    descriptor = _open_for_write(path)
    if not _verified_regular(descriptor):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    try:
        os.ftruncate(descriptor, 0)
    except BaseException:
        os.close(descriptor)
        raise
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
