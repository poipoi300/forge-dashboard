"""Refresh local account usage and persist reservations before dispatch."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from forge_dashboard.core.db import Database
from forge_dashboard.domain.admission import (
    MAX_AGE_S,
    AdmissionDenied,
    ProviderRoute,
    QuotaLedger,
    QuotaPolicy,
    QuotaSnapshot,
)
from forge_dashboard.process import tree

if sys.platform != "win32":
    import fcntl

NAMESPACE = "model-admission"
REFRESH_TIMEOUT_S = 40


def provider_executable(provider: ProviderRoute) -> str:
    """Resolve the native executable using the same machine override as the quota feed."""
    machine = Path.home() / ".agents" / "machine.json"
    configured = None
    try:
        if machine.is_file():
            data = json.loads(machine.read_bytes())
            configured = data.get("providers", {}).get(provider)
        path = Path(configured or shutil.which(provider) or "")
    except (OSError, ValueError, AttributeError, TypeError):
        raise AdmissionDenied("native provider executable configuration is invalid") from None
    if not path.is_absolute() or not path.is_file():
        raise AdmissionDenied(f"native {provider} executable is unavailable")
    return str(path)


async def refresh_usage(provider: ProviderRoute) -> QuotaSnapshot:
    """Invoke the maintainer's feed and consume its structured, atomically written snapshot."""
    usage = Path.home() / ".agents" / "usage"
    script = usage / "budget.py"
    started_at = time.time()
    try:
        result = await tree.run(
            [sys.executable, "-I", "-B", str(script), "--refresh"],
            Path.home(),
            tree.minimal_env(),
            timeout_s=REFRESH_TIMEOUT_S,
        )
        if not result.ok:
            raise AdmissionDenied("quota feed refresh failed")
        raw = await asyncio.to_thread((usage / "state" / f"{provider}.json").read_bytes)
        snapshot = QuotaSnapshot.model_validate_json(raw)
    except (OSError, ValidationError):
        raise AdmissionDenied("quota feed is missing or invalid") from None
    if snapshot.observed_at < started_at:
        raise AdmissionDenied("quota feed did not return a fresh observation")
    return snapshot


class ModelAdmission:
    def __init__(
        self,
        db: Database,
        *,
        feed: Callable[[ProviderRoute], Awaitable[QuotaSnapshot]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db = db
        self._feed = feed
        self._clock = clock
        self._refresh_lock = asyncio.Lock()
        self._leases = db.path.parent / "model-calls"

    @contextmanager
    def lease(self, call_id: str) -> Iterator[tuple[int, ...]]:
        """Keep a POSIX reservation live if its native harness outlives the dashboard."""
        if sys.platform != "win32":
            self._leases.mkdir(exist_ok=True)
            with (self._leases / call_id).open("xb") as lease:
                fcntl.flock(lease, fcntl.LOCK_EX)
                yield (lease.fileno(),)
        else:
            # The process tree's Job Object terminates the harness when its owner dies.
            yield ()

    def _can_finish(self, call_id: str) -> bool:
        if sys.platform != "win32":
            lease = self._leases / call_id
            try:
                with lease.open("rb") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lease.unlink()
            except BlockingIOError:
                return False
            except FileNotFoundError:
                return True
        return True

    async def reserve(
        self,
        provider: ProviderRoute,
        call_id: str,
        *,
        job_id: str,
        repo: str,
        kind: str,
        policy: QuotaPolicy,
        share: float,
    ) -> float:
        async with self._refresh_lock:
            await self._recover_provider(provider)
            snapshot = await self._feed(provider)
        while True:
            previous = await self._db.kv_get(NAMESPACE, provider)
            ledger = QuotaLedger.model_validate(previous) if previous is not None else QuotaLedger()
            now = self._clock()
            ledger.reconcile(snapshot, provider, policy, now)
            denied: AdmissionDenied | None = None
            try:
                if snapshot.ordinary_usage_allowed is False or snapshot.limit_reached:
                    raise AdmissionDenied("the provider reports a usage limit")
                ledger.reserve(call_id, job_id=job_id, repo=repo, kind=kind, policy=policy, share=share, now=now)
            except AdmissionDenied as error:
                denied = error
            if await self._db.kv_compare_and_set(NAMESPACE, provider, previous, ledger.model_dump(mode="json")):
                if denied is not None:
                    raise denied
                return min(
                    snapshot.observed_at + MAX_AGE_S, *(row.observed.resets_at for row in ledger.windows.values())
                )

    async def finish(self, provider: str, call_id: str, *, dispatched: bool = True) -> None:
        """Wait for a later snapshot before releasing the hold, even on timeout or cancellation."""
        if not self._can_finish(call_id):
            return
        ended_at = self._clock()
        while (previous := await self._db.kv_get(NAMESPACE, provider)) is not None:
            ledger = QuotaLedger.model_validate(previous)
            reservation = ledger.reservations.get(call_id)
            if reservation is None or reservation.ended_at is not None:
                return
            if dispatched:
                reservation.ended_at = ended_at
            else:
                del ledger.reservations[call_id]
            if await self._db.kv_compare_and_set(NAMESPACE, provider, previous, ledger.model_dump(mode="json")):
                return

    async def recover(self) -> None:
        """Keep interrupted calls reserved until the next observation after restart."""
        for provider in await self._db.kv_all(NAMESPACE):
            await self._recover_provider(provider)

    async def _recover_provider(self, provider: str) -> None:
        raw = await self._db.kv_get(NAMESPACE, provider)
        if raw is None:
            return
        ledger = QuotaLedger.model_validate(raw)
        for call_id, reservation in ledger.reservations.items():
            if reservation.ended_at is not None:
                continue
            row = await self._db.fetch_one("SELECT ended_at FROM jobs WHERE id = ?", (reservation.job_id,))
            if row is not None and row["ended_at"] is not None:
                await self.finish(provider, call_id)
