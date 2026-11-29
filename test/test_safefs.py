"""Symlink-refusing file access: what is refused, what is skipped, and that no descriptor is ever left open."""

import os
import sys
from collections.abc import Callable
from pathlib import Path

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
    real_open = os.open

    def swap_then_open(path: str | Path, flags: int, mode: int = 0o777) -> int:
        if Path(path) == target and not os.path.lexists(target):
            _symlink(target, created)
        return real_open(path, flags, mode)

    monkeypatch.setattr(safefs, "NOFOLLOW", 0)
    monkeypatch.setattr(os, "open", swap_then_open)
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
