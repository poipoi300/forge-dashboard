"""Helpers shared by tests that are plain functions rather than fixtures."""

import asyncio
import sys
import time
from collections.abc import Callable
from pathlib import Path

from forge_dashboard.domain.harness import HarnessConfig

FAKE_HARNESS = Path(__file__).parent / "fixtures" / "fake_harness.py"


def fake_harness_config(*args: str) -> HarnessConfig:
    """The harness pointed at the deterministic fake agent."""
    return HarnessConfig(command=[sys.executable, str(FAKE_HARNESS), *args])


async def wait_for(condition: Callable[[], bool], timeout_s: float = 15.0, interval_s: float = 0.05) -> None:
    """Poll `condition` until it holds; fail the test after `timeout_s`."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not met within {timeout_s}s")
        await asyncio.sleep(interval_s)


def open_files_under(root: Path) -> list[str]:
    """Files under `root` this process holds open (Linux: read from /proc), to prove a call left none behind."""
    fds = Path("/proc/self/fd")
    held = []
    for descriptor in fds.iterdir():
        try:
            target = str(descriptor.readlink())
        except OSError:
            continue  # the directory listing's own descriptor, or one closed meanwhile
        if target.startswith(str(root)):
            held.append(target)
    return held
