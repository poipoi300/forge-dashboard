"""Symlink-refusing file access: what is refused, what is skipped, and that no descriptor is ever left open."""

import ctypes
import errno
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from testing_support import open_files_under

from forge_dashboard import safefs
from forge_dashboard.safefs import NOFOLLOW, SymlinkRefused, read_text, write_text

needs_nofollow = pytest.mark.skipif(NOFOLLOW == 0, reason="this platform cannot refuse a symlink at open")
needs_proc_fd = pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="open descriptors are counted in /proc")


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("this platform cannot create symlinks")


@pytest.fixture
def external(tmp_path: Path) -> Path:
    outside = tmp_path / "outside.txt"
    outside.write_text("external\n", encoding="utf-8", newline="\n")
    return outside


def test_a_regular_file_round_trips_with_lf_newlines(tmp_path: Path) -> None:
    path = tmp_path / "plain.txt"
    assert read_text(path) is None
    write_text(path, "one\ntwo\n")
    write_text(path, "three\n")
    assert path.read_bytes() == b"three\n" and read_text(path) == "three\n"


@pytest.mark.parametrize("kind", ["file", "dangling", "directory", "loop"])
def test_every_kind_of_symlink_is_refused_for_reading_and_writing(tmp_path: Path, external: Path, kind: str) -> None:
    link = tmp_path / "link"
    match kind:
        case "file":
            _symlink(link, external)
        case "dangling":
            _symlink(link, tmp_path / "missing")
        case "directory":
            (tmp_path / "dir").mkdir()
            _symlink(link, tmp_path / "dir", directory=True)
        case _:
            _symlink(link, link)
    with pytest.raises(SymlinkRefused):
        read_text(link)
    with pytest.raises(SymlinkRefused):
        write_text(link, "changed\n")
    assert external.read_text(encoding="utf-8") == "external\n"
    assert not (tmp_path / "missing").exists()


@needs_nofollow
@pytest.mark.parametrize("access", [read_text, lambda path: write_text(path, "changed\n")])
def test_a_symlink_swapped_in_after_the_check_is_refused_by_the_kernel(
    tmp_path: Path, external: Path, monkeypatch: pytest.MonkeyPatch, access: Callable[[Path], object]
) -> None:
    link = tmp_path / "link"
    _symlink(link, external)
    monkeypatch.setattr(Path, "is_symlink", lambda self: False)
    with pytest.raises(SymlinkRefused):
        access(link)
    assert external.read_text(encoding="utf-8") == "external\n"


@pytest.mark.parametrize("access", [read_text, lambda path: write_text(path, "changed\n")])
def test_without_o_nofollow_a_link_swapped_in_during_the_open_is_caught_after_it(
    tmp_path: Path, external: Path, monkeypatch: pytest.MonkeyPatch, access: Callable[[Path], object]
) -> None:
    target = tmp_path / "target"
    target.write_text("regular\n", encoding="utf-8", newline="\n")
    real_open = os.open

    def swap_then_open(path: str | Path, flags: int, mode: int = 0o777) -> int:
        target.unlink()
        _symlink(target, external)
        return real_open(path, flags, mode)

    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(SymlinkRefused):
        access(target)
    assert external.read_text(encoding="utf-8") == "external\n"


def test_a_directory_reads_as_absent_and_cannot_be_written(tmp_path: Path) -> None:
    folder = tmp_path / "AGENTS.md"
    folder.mkdir()
    assert read_text(folder) is None
    with pytest.raises(IsADirectoryError):
        write_text(folder, "text\n")


def test_without_o_nofollow_a_swapped_dangling_symlink_creates_no_external_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    created = outside / "created.txt"
    target = tmp_path / "target"
    real_create = safefs._create_new_no_follow

    def swap_then_create(path: Path) -> int:
        if path == target and not os.path.lexists(target):
            _symlink(target, created)
        return real_create(path)

    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(safefs, "_create_new_no_follow", swap_then_create)
    with pytest.raises(SymlinkRefused):
        write_text(target, "changed\n")
    assert not created.exists()


def test_without_o_nofollow_a_swapped_dangling_symlink_is_refused_on_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.write_text("regular\n", encoding="utf-8", newline="\n")
    real_open = os.open

    def swap_then_open(path: str | Path, flags: int, mode: int = 0o777) -> int:
        if Path(path) == target and not target.is_symlink():
            target.unlink()
            _symlink(target, tmp_path / "missing.txt")
        return real_open(path, flags, mode)

    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(SymlinkRefused):
        read_text(target)


def test_worktree_symlinks_reports_committed_symlinks_inside_real_venv_and_node_modules(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    _symlink(wt / ".venv", outside, directory=True)
    _symlink(wt / "node_modules", outside, directory=True)
    assert safefs.worktree_symlinks(wt) == [".venv", "node_modules"]
    (wt / ".venv").unlink()
    (wt / ".venv").mkdir()
    _symlink(wt / ".venv" / "python", outside)
    (wt / "node_modules").unlink()
    (wt / "node_modules" / "pkg").mkdir(parents=True)
    _symlink(wt / "node_modules" / "pkg" / "index.js", outside / "target.js")
    assert safefs.worktree_symlinks(wt) == [".venv/python", "node_modules/pkg/index.js"]


def test_a_fifo_returns_none_on_read_and_raises_without_blocking_on_write(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("FIFOs are POSIX-only")
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert read_text(fifo) is None
    with pytest.raises(OSError, match="not a regular file"):
        write_text(fifo, "text\n")


def test_non_utf8_bytes_raise_a_decode_error(tmp_path: Path) -> None:
    path = tmp_path / "binary"
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(UnicodeDecodeError):
        read_text(path)
    assert "\ufffd" in (read_text(path, errors="replace") or "")


def test_without_o_nofollow_swapped_directory_or_unreadable_symlinks_raise_symlink_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext_dir = tmp_path / "ext_dir"
    ext_dir.mkdir()
    target = tmp_path / "target"
    target.write_text("regular\n", encoding="utf-8", newline="\n")
    real_open = os.open

    def swap_to_dir(path: str | Path, flags: int, mode: int = 0o777) -> int:
        if Path(path) == target and not (flags & os.O_EXCL) and not target.is_symlink():
            target.unlink()
            _symlink(target, ext_dir, directory=True)
        return real_open(path, flags, mode)

    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(os, "open", swap_to_dir)
    with pytest.raises(SymlinkRefused):
        write_text(target, "changed\n")


@needs_proc_fd
def test_no_descriptor_leaks_on_any_outcome(tmp_path: Path, external: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    binary = tmp_path / "binary"
    binary.write_bytes(b"\xff\xfe\x00")
    link = tmp_path / "link"
    _symlink(link, external)
    plain = tmp_path / "plain"
    plain.write_text("text\n", encoding="utf-8", newline="\n")
    for _ in range(25):
        assert read_text(folder) is None and read_text(plain) == "text\n" and read_text(tmp_path / "none") is None
        with pytest.raises(UnicodeDecodeError):
            read_text(binary)
        with pytest.raises(SymlinkRefused):
            read_text(link)
        with pytest.raises(SymlinkRefused):
            write_text(link, "x\n")
        with pytest.raises(IsADirectoryError):
            write_text(folder, "x\n")
        write_text(plain, "text\n")
    assert open_files_under(tmp_path) == []


def test_win32_create_new_no_follow_uses_reparse_safe_flags_and_handles_errors(tmp_path: Path) -> None:
    calls: list[tuple[object, ...]] = []
    closed: list[int] = []
    osf_calls: list[tuple[int, int]] = []
    last_error = 0
    next_handle: int | None = 0x1234

    def fake_create_file(
        name: str,
        access: int,
        share: int,
        security: None,
        disposition: int,
        flags: int,
        template: None,
    ) -> int | None:
        calls.append((name, access, share, security, disposition, flags, template))
        return next_handle

    def fake_close_handle(handle: int) -> int:
        closed.append(handle)
        return 1

    def fake_open_osfhandle(handle: int, flags: int) -> int:
        osf_calls.append((handle, flags))
        if handle == 0x5678:
            raise OSError(errno.EMFILE, "too many open files")
        return 99

    def fake_win_error(code: int) -> OSError:
        if code == 80:
            return FileExistsError(errno.EEXIST, "The file exists.")
        return PermissionError(errno.EACCES, "Access is denied.")

    kernel32 = SimpleNamespace(CreateFileW=fake_create_file, CloseHandle=fake_close_handle)
    api = safefs._bind_win32_create_api(kernel32, fake_open_osfhandle, lambda: last_error, fake_win_error)
    assert kernel32.CreateFileW.argtypes == (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    assert kernel32.CreateFileW.restype is ctypes.c_void_p
    assert kernel32.CloseHandle.argtypes == (ctypes.c_void_p,)
    assert kernel32.CloseHandle.restype is ctypes.c_int

    target = tmp_path / "fresh.txt"
    assert safefs._win32_create_new_no_follow(target, api=api) == 99
    assert calls[-1] == (
        os.fspath(target),
        safefs._WIN_GENERIC_WRITE | safefs._WIN_FILE_READ_ATTRIBUTES,
        safefs._WIN_FILE_SHARE_ALL,
        None,
        safefs._WIN_CREATE_NEW,
        safefs._WIN_FILE_ATTRIBUTE_NORMAL | safefs._WIN_FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    assert osf_calls[-1] == (0x1234, safefs._WIN_O_BINARY | safefs._WIN_O_NOINHERIT)
    assert closed == []

    # If wrapping the handle into a CRT descriptor fails, the raw handle is closed immediately.
    next_handle = 0x5678
    with pytest.raises(OSError, match="too many open files"):
        safefs._win32_create_new_no_follow(target, api=api)
    assert closed == [0x5678]

    # INVALID_HANDLE_VALUE and NULL both translate the captured Win32 last error.
    next_handle = safefs._WIN_INVALID_HANDLE_VALUE
    last_error = 80
    with pytest.raises(FileExistsError):
        safefs._win32_create_new_no_follow(target, api=api)
    next_handle = None
    last_error = 5
    with pytest.raises(PermissionError):
        safefs._win32_create_new_no_follow(target, api=api)

    if sys.platform != "win32":
        with pytest.raises(RuntimeError, match="Windows"):
            safefs._win32_create_api()


def test_win32_exclusive_create_refuses_swapped_dangling_and_directory_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    created = outside / "created.txt"
    ext_dir = tmp_path / "ext_dir"
    ext_dir.mkdir()
    real_open = os.open
    last_error = 0
    swap_kind: str | None = None
    target = tmp_path / "target"

    def fake_create_file(
        name: str,
        access: int,
        share: int,
        security: None,
        disposition: int,
        flags: int,
        template: None,
    ) -> int | None:
        nonlocal last_error
        path = Path(name)
        assert disposition == safefs._WIN_CREATE_NEW
        assert flags & safefs._WIN_FILE_FLAG_OPEN_REPARSE_POINT
        if path == target and swap_kind == "dangling" and not os.path.lexists(target):
            _symlink(target, created)
        elif path == target and swap_kind == "dir-link" and not os.path.lexists(target):
            _symlink(target, ext_dir, directory=True)
        if swap_kind == "denied":
            last_error = 5
            return safefs._WIN_INVALID_HANDLE_VALUE
        if os.path.lexists(path):
            # Windows returns ERROR_ACCESS_DENIED on some directory reparse points and ERROR_FILE_EXISTS otherwise.
            last_error = 5 if swap_kind == "dir-link" else 80
            return safefs._WIN_INVALID_HANDLE_VALUE
        return real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)

    def fake_win_error(code: int) -> OSError:
        if code == 80:
            return FileExistsError(errno.EEXIST, "The file exists.")
        return PermissionError(errno.EACCES, "Access is denied.")

    def fake_close_handle(handle: int) -> int:
        os.close(handle)
        return 1

    api = safefs._Win32CreateAPI(
        create_file=fake_create_file,
        open_osfhandle=lambda handle, _flags: handle,
        close_handle=fake_close_handle,
        get_last_error=lambda: last_error,
        win_error=fake_win_error,
    )
    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(safefs, "_create_new_no_follow", lambda path: safefs._win32_create_new_no_follow(path, api=api))

    # Dangling symlink swapped in during CREATE_NEW never creates the external target.
    swap_kind = "dangling"
    with pytest.raises(SymlinkRefused):
        write_text(target, "changed\n")
    assert not created.exists()
    target.unlink()

    # Directory symlink returning ERROR_ACCESS_DENIED from CREATE_NEW still raises SymlinkRefused.
    swap_kind = "dir-link"
    with pytest.raises(SymlinkRefused):
        write_text(target, "changed\n")
    target.unlink()

    # Genuine PermissionError on a non-symlink path is not masked as SymlinkRefused.
    swap_kind = "denied"
    with pytest.raises(PermissionError):
        write_text(target, "changed\n")

    # Fresh regular target and subsequent shorter overwrite both succeed with LF newlines.
    swap_kind = None
    write_text(target, "hello\nworld\n")
    assert target.read_bytes() == b"hello\nworld\n"
    write_text(target, "short\n")
    assert target.read_bytes() == b"short\n"


def test_without_o_nofollow_permission_error_on_regular_file_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "locked.txt"
    target.write_text("secret\n", encoding="utf-8", newline="\n")
    real_open = os.open

    def deny_target(path: str | Path, flags: int, mode: int = 0o777) -> int:
        if Path(path) == target:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(os, "open", deny_target)
    with pytest.raises(PermissionError):
        read_text(target)
