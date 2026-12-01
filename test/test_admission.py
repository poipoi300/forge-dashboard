"""Provider snapshots replay through the same durable admission policy as automated jobs."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path

import pytest
from pydantic import JsonValue, ValidationError

from forge_dashboard.core.db import Database
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.domain.admission import (
    SOURCES,
    AdmissionDenied,
    ProviderRoute,
    QuotaLedger,
    QuotaPolicy,
    QuotaSnapshot,
    QuotaWindow,
)
from forge_dashboard.process import tree
from forge_dashboard.services.admission import (
    NAMESPACE,
    ModelAdmission,
    QueuedCall,
    _next_call,
    provider_executable,
    refresh_usage,
)

NOW = 1_800_000_000.0
SHORT = NOW + 600
WEEK = NOW + 7200
HOURS_5 = 18_000
DAYS_7 = 604_800
POLICY = QuotaPolicy(ceiling_percent=90, interactive_reserve_percent=10, initial_call_percent=2)
REPO = "team/widget"


def window(label: str, used: float, reset: float, duration: float) -> QuotaWindow:
    return QuotaWindow(label=label, used_percent=used, resets_at=reset, window_seconds=duration)


def claude(
    *,
    now: float = NOW,
    short_used: float = 20,
    short_reset: float = SHORT,
    weekly_used: float = 30,
    weekly_reset: float = WEEK,
) -> QuotaSnapshot:
    return QuotaSnapshot(
        source=SOURCES["claude"],
        observed_at=now,
        windows=(
            window("5h", short_used, short_reset, HOURS_5),
            window("7d", weekly_used, weekly_reset, DAYS_7),
            window("7d-Fable", 0, WEEK, DAYS_7),
        ),
    )


class SimulatedFeed:
    def __init__(self, snapshot: QuotaSnapshot, now: float = NOW) -> None:
        self.snapshot = snapshot
        self.now = now

    async def read(self, _provider: ProviderRoute) -> QuotaSnapshot:
        return self.snapshot

    def clock(self) -> float:
        return self.now


@pytest.fixture
async def db(data_paths: DataPaths) -> AsyncIterator[Database]:
    database = await Database.open(data_paths.database)
    try:
        yield database
    finally:
        await database.close()


async def reserve(
    admission: ModelAdmission,
    key: str,
    *,
    provider: ProviderRoute = "claude",
    kind: str = "fix",
    repo: str = REPO,
    shares: Mapping[str, float] | None = None,
    policy: QuotaPolicy = POLICY,
) -> None:
    await admission.reserve(
        provider,
        key,
        job_id=key,
        repo=repo,
        kind=kind,
        policy=policy,
        shares=shares or {repo: 1},
    )


async def load(db: Database, provider: ProviderRoute = "claude") -> QuotaLedger:
    return QuotaLedger.model_validate(await db.kv_get(NAMESPACE, provider))


async def test_concurrent_calls_cannot_spend_one_windows_headroom_twice(
    db: Database, data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pace is 77.33% in the short window and usage is 74%, leaving room for just one 2% hold.
    feed = SimulatedFeed(claude(short_used=74))
    other_db = await Database.open(data_paths.database)
    try:
        # Both processes must make their first decision against the same persisted state.
        reads = asyncio.Barrier(2)
        for connection in (db, other_db):
            original = connection.kv_get

            async def synchronized_read(
                namespace: str, key: str, *, read: Callable[[str, str], Awaitable[JsonValue | None]] = original
            ) -> JsonValue | None:
                previous = await read(namespace, key)
                if previous is None:
                    await reads.wait()
                return previous

            monkeypatch.setattr(connection, "kv_get", synchronized_read)
        first = ModelAdmission(db, feed=feed.read, clock=feed.clock)
        second = ModelAdmission(other_db, feed=feed.read, clock=feed.clock)
        results = await asyncio.wait_for(
            asyncio.gather(
                reserve(first, "council", kind="council"),
                reserve(second, "composer", kind="composer"),
                return_exceptions=True,
            ),
            timeout=5,
        )
        assert results.count(None) == 1
        [denied] = [result for result in results if isinstance(result, AdmissionDenied)]
        assert "pace" in str(denied) and "5h" in str(denied)
        ledger = await load(db)
        [active] = ledger.reservations.values()
        for label, account in ledger.windows.items():
            assert account.booked + active.windows[label].percent <= POLICY.budget < POLICY.ceiling_percent
    finally:
        await other_db.close()


async def test_project_allocation_charges_each_kind_and_keeps_another_projects_share(db: Database) -> None:
    feed = SimulatedFeed(claude(short_used=0, weekly_used=0))
    other = "team/other"
    shares = {REPO: 0.25, other: 0.75}
    policy = QuotaPolicy(ceiling_percent=30, interactive_reserve_percent=2, initial_call_percent=2)
    entered, ready = asyncio.Event(), asyncio.Event()

    async def delayed_feed(provider: ProviderRoute) -> QuotaSnapshot:
        entered.set()
        await ready.wait()
        return await feed.read(provider)

    admission = ModelAdmission(db, feed=delayed_feed, clock=feed.clock)
    burst = [
        asyncio.create_task(reserve(admission, str(i), kind=kind, shares=shares, policy=policy))
        for i, kind in enumerate(("council", "composer", "review", "fix") * 4)
    ]
    await entered.wait()
    other_jobs = [
        asyncio.create_task(reserve(admission, f"other-{i}", repo=other, shares=shares, policy=policy))
        for i in range(10)
    ]
    ready.set()
    results = await asyncio.wait_for(asyncio.gather(*burst, *other_jobs, return_exceptions=True), timeout=5)
    assert results[-10:] == [None] * 10
    assert sum(result is None for result in results[:16]) == 3
    assert all(result is None or isinstance(result, AdmissionDenied) for result in results)
    ledger = await load(db)
    assert {item.kind for item in ledger.reservations.values() if item.repo == REPO} == {
        "council",
        "composer",
        "review",
    }


async def test_idle_allocation_can_be_borrowed_below_the_interactive_reserve(db: Database) -> None:
    feed = SimulatedFeed(claude(short_used=0, weekly_used=0))
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    shares = {REPO: 0.25, "team/idle": 0.75}
    for index in range(38):
        await reserve(admission, str(index), shares=shares)
    with pytest.raises(AdmissionDenied, match="pace"):
        await reserve(admission, "beyond-pace", shares=shares)
    with pytest.raises(AdmissionDenied, match="allocation is zero"):
        await reserve(admission, "disabled", shares=shares, repo="team/disabled")
    ledger = await load(db)
    assert sum(hold.windows["5h"].percent for hold in ledger.reservations.values()) == 76


async def test_a_triage_burst_preserves_an_upstream_projects_share(db: Database) -> None:
    feed = SimulatedFeed(claude(short_used=0, weekly_used=0))
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    other = "team/issue-queued"
    shares = {REPO: 0.25, other: 0.75}
    policy = QuotaPolicy(ceiling_percent=30, interactive_reserve_percent=2, initial_call_percent=2)

    async def upstream(_provider: ProviderRoute) -> set[str]:
        return {other}

    admission.queued_repos = upstream
    for kind in ("council", "composer", "review"):
        await reserve(admission, kind, kind=kind, shares=shares, policy=policy)
    with pytest.raises(AdmissionDenied, match="allocation is protected"):
        await reserve(admission, "more-triage", kind="council", shares=shares, policy=policy)
    for index in range(10):
        await reserve(admission, f"fix-{index}", repo=other, shares=shares, policy=policy)
    ledger = await load(db)
    assert sum(hold.windows["5h"].percent for hold in ledger.reservations.values() if hold.repo == other) == 20


@pytest.mark.parametrize("observe_while_active", [False, True])
async def test_overlapping_calls_share_one_provider_debit(db: Database, observe_while_active: bool) -> None:
    other = "team/other"
    shares = {REPO: 0.5, other: 0.5}
    feed = SimulatedFeed(claude(short_used=0, weekly_used=0))
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    ledger = QuotaLedger(estimates={"fix": dict.fromkeys(("5h", "7d", "7d-Fable"), 6)})
    await db.kv_put(NAMESPACE, "claude", ledger.model_dump(mode="json"))
    await reserve(admission, "council", kind="council", shares=shares)
    await reserve(admission, "fix", repo=other, shares=shares)
    await admission.start_call("claude", "council")
    await admission.start_call("claude", "fix")
    if observe_while_active:
        feed.now += 1
        feed.snapshot = claude(now=feed.now, short_used=8, weekly_used=8)
        observed = await admission.refresh_ledger("claude", POLICY)
        narrow = QuotaPolicy(ceiling_percent=14, interactive_reserve_percent=2, initial_call_percent=2)
        assert observed.quote(REPO, "council", narrow, shares, (), feed.now)["5h"].percent == 2
    await admission.finish("claude", "council")
    await admission.finish("claude", "fix")
    feed.now += 1
    feed.snapshot = claude(now=feed.now, short_used=8, weekly_used=8)

    ledger = await admission.refresh_ledger("claude", POLICY)
    assert not ledger.reservations
    assert ledger.windows["5h"].projects == {REPO: 2, other: 6}
    assert ledger.windows["5h"].booked == 8
    assert ledger.estimates["fix"]["5h"] == 6 and ledger.estimates["council"]["5h"] == 2


async def test_cancelling_the_selected_call_wakes_the_next_waiter(db: Database) -> None:
    other = "team/other"
    shares = {REPO: 0.25, other: 0.75}
    first_feed, choose, selected_feed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    feed_reads = 0

    async def feed(_provider: ProviderRoute) -> QuotaSnapshot:
        nonlocal feed_reads
        feed_reads += 1
        if feed_reads == 1:
            first_feed.set()
            await choose.wait()
        elif feed_reads == 2:
            selected_feed.set()
            await asyncio.Future[None]()
        return claude(short_used=0, weekly_used=0)

    admission = ModelAdmission(db, feed=feed, clock=lambda: NOW)
    first = asyncio.create_task(reserve(admission, "first", shares=shares))
    await first_feed.wait()
    selected = asyncio.create_task(reserve(admission, "selected", shares=shares, repo=other))
    choose.set()
    try:
        await asyncio.wait_for(selected_feed.wait(), 5)
        selected.cancel()
        with pytest.raises(asyncio.CancelledError):
            await selected
        await asyncio.wait_for(first, 5)
    finally:
        first.cancel()
        selected.cancel()
    assert set((await load(db)).reservations) == {"first"}


def test_weighted_mix_tracks_shares_across_independent_resets() -> None:
    other = "team/other"
    shares = {REPO: 0.60, other: 0.40}
    policy = QuotaPolicy(ceiling_percent=90, interactive_reserve_percent=10, initial_call_percent=1)
    durations = {"5h": 100, "7d": 250}
    windows = dict.fromkeys(durations, 0)
    usage = dict.fromkeys(durations, 0)
    costs = {"council": 1, "composer": 2, "review": 1, "fix": 3}
    ledger = QuotaLedger(estimates={kind: dict.fromkeys(durations, cost) for kind, cost in costs.items()})
    serial = 0
    completed = dict.fromkeys(durations, 0)
    kind_index = dict.fromkeys(shares, 0)
    kinds = tuple(costs)
    used_kinds: set[str] = set()

    def observe(step: int, serial: int) -> float:
        now = NOW + step + serial / 1000
        snapshot = QuotaSnapshot(
            source=SOURCES["claude"],
            observed_at=now,
            windows=tuple(
                window(label, usage[label], NOW + (windows[label] + 1) * seconds, seconds)
                for label, seconds in durations.items()
            ),
        )
        ledger.reconcile(snapshot, "claude", policy, now)
        return now

    for step in range(5, 501, 5):
        for label, duration in durations.items():
            if step % duration == 0:
                spend = ledger.windows[label].projects
                total = sum(spend.values())
                assert total > 0
                # A whole call is indivisible. Allow one largest call's cost per completed window.
                assert spend[REPO] == pytest.approx(shares[REPO] * total, abs=max(costs.values()))
                completed[label] += 1
                windows[label] += 1
                usage[label] = 0
        now = observe(step, serial)
        # Both projects remain backlogged with a recurring mix of triage, reviews and fixes.
        while True:
            waiting = {repo: QueuedCall(repo, kinds[kind_index[repo] % len(kinds)]) for repo in shares}
            eligible = {}
            for key, call in waiting.items():
                try:
                    ledger.quote(call.repo, call.kind, policy, shares, shares.keys(), now)
                except AdmissionDenied:
                    continue
                eligible[key] = call
            if not eligible:
                break
            selected = _next_call(ledger, eligible, policy, shares, set(shares), now)
            assert selected is not None
            call = eligible[selected]
            used_kinds.add(call.kind)
            kind_index[call.repo] += 1
            call_id = str(serial)
            ledger.reserve(
                call_id,
                job_id=call_id,
                repo=call.repo,
                kind=call.kind,
                policy=policy,
                shares=shares,
                waiting=shares.keys(),
                now=now,
            )
            ledger.reservations[call_id].dispatched = True
            ledger.reservations[call_id].ended_at = now + 0.0001
            for label in usage:
                usage[label] += costs[call.kind]
                assert usage[label] <= policy.ceiling_percent - policy.interactive_reserve_percent
            serial += 1
            now = observe(step, serial)

    assert completed == {"5h": 5, "7d": 2}
    assert used_kinds == costs.keys()


async def test_next_post_call_observation_trains_each_window_and_keeps_largest_delta(db: Database) -> None:
    feed = SimulatedFeed(claude())
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    await reserve(admission, "first")
    feed.now = NOW + 10
    await admission.finish("claude", "first")
    await admission.finish("claude", "first")
    await admission.finish("claude", "unknown")

    # A snapshot taken before completion cannot clear the first reservation.
    await reserve(admission, "other", kind="review")
    ledger = await load(db)
    assert set(ledger.reservations) == {"first", "other"}
    assert not ledger.estimates
    feed.now = NOW + 20
    feed.snapshot = claude(now=feed.now, short_used=25, weekly_used=33, weekly_reset=WEEK + 0.4)
    await reserve(admission, "repeat")
    ledger = await load(db)
    assert set(ledger.reservations) == {"other", "repeat"}
    assert ledger.estimates["fix"] == {"5h": 5, "7d": 3, "7d-Fable": 0}
    assert ledger.reservations["repeat"].windows["5h"].percent == 5
    assert ledger.windows["7d"].projects == {REPO: 3}
    assert ledger.windows["7d-Fable"].projects == {REPO: 2}

    await admission.finish("claude", "repeat")
    feed.now += 5
    feed.snapshot = claude(now=feed.now, short_used=26, weekly_used=34)
    await reserve(admission, "last")
    ledger = await load(db)
    assert ledger.estimates["fix"]["5h"] == 5
    assert ledger.windows["5h"].booked == 30
    assert ledger.windows["5h"].projects == {REPO: 10}


async def test_reset_requires_fresh_evidence_and_retains_calls_crossing_it(db: Database) -> None:
    feed = SimulatedFeed(claude())
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    await reserve(admission, "ended")
    await admission.finish("claude", "ended")
    await reserve(admission, "crossing")

    feed.now = SHORT + 10
    feed.snapshot = claude(now=SHORT - 10)
    with pytest.raises(AdmissionDenied, match="no current observation"):
        await reserve(admission, "pre-reset")

    feed.snapshot = claude(now=feed.now, short_used=0, short_reset=SHORT + HOURS_5)
    with pytest.raises(AdmissionDenied, match="pace"):
        await reserve(admission, "too-early")
    ledger = await load(db)
    assert set(ledger.reservations) == {"crossing"}
    assert ledger.windows["5h"].booked == 0 and not ledger.windows["5h"].projects
    assert ledger.windows["7d"].projects == {REPO: 2}

    await admission.finish("claude", "crossing")
    feed.now = SHORT + 5400
    feed.snapshot = claude(now=feed.now, short_used=2, short_reset=SHORT + HOURS_5)
    await reserve(admission, "after")
    ledger = await load(db)
    assert set(ledger.reservations) == {"after"}
    assert ledger.windows["5h"].projects == {REPO: 2}
    assert ledger.windows["7d"].projects == {REPO: 4}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"observed_at": NOW - 301}, "stale"),
        ({"observed_at": NOW + 0.1}, "stale"),
        ({"error": "refresh failed"}, "stale"),
        ({"historical": True}, "stale"),
        ({"source": "Claude native statusLine"}, "stale"),
        ({"windows": claude().windows[1:]}, "missing quota windows: 5h"),
        ({"windows": (*claude().windows, claude().windows[0])}, "duplicate quota window"),
        ({"windows": (window("5h", 0, NOW + HOURS_5 + 1, HOURS_5), *claude().windows[1:])}, "no current observation"),
        ({"limit_reached": True}, "provider reports a usage limit"),
        ({"ordinary_usage_allowed": False}, "provider reports a usage limit"),
    ],
)
async def test_unknown_or_invalid_quota_evidence_refuses_calls(
    db: Database, changes: dict[str, object], reason: str
) -> None:
    feed = SimulatedFeed(claude().model_copy(update=changes))
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    with pytest.raises(AdmissionDenied, match=reason):
        await reserve(admission, "denied")
    state = await db.kv_get(NAMESPACE, "claude")
    assert state is None or not QuotaLedger.model_validate(state).reservations


async def test_required_scoped_windows_and_the_most_restrictive_window_are_enforced(db: Database) -> None:
    full = claude()
    unscoped = full.model_copy(update={"windows": full.windows[:2]})
    feed = SimulatedFeed(unscoped)
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    with pytest.raises(AdmissionDenied, match="missing quota windows: 7d-Fable"):
        await reserve(admission, "missing", policy=QuotaPolicy(required_windows=("7d-Fable",)))
    feed.snapshot = full.model_copy(update={"windows": (*full.windows[:2], window("7d-Fable", 79, WEEK, DAYS_7))})
    with pytest.raises(AdmissionDenied, match=r"ceiling or interactive reserve.*7d-Fable"):
        await reserve(admission, "scoped")
    feed.snapshot = unscoped
    with pytest.raises(AdmissionDenied, match="missing quota windows: 7d-Fable"):
        await reserve(admission, "disappeared")


async def test_older_or_premature_reset_observations_cannot_reduce_the_ledger(db: Database) -> None:
    feed = SimulatedFeed(claude())
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    await reserve(admission, "current")
    feed.snapshot = claude(now=NOW - 1)
    with pytest.raises(AdmissionDenied, match="predates"):
        await reserve(admission, "rollback")
    feed.snapshot = claude(short_reset=SHORT + 30)
    with pytest.raises(AdmissionDenied, match="changed before"):
        await reserve(admission, "shifted")
    assert set((await load(db)).reservations) == {"current"}


async def test_codex_weekly_bucket_matches_across_slot_changes(db: Database) -> None:
    snapshot = QuotaSnapshot(
        source=SOURCES["codex"],
        observed_at=NOW,
        windows=(window("codex/primary (10080m)", 16, WEEK, DAYS_7),),
    )
    feed = SimulatedFeed(snapshot)
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    with pytest.raises(AdmissionDenied, match="missing quota windows: codex/300m"):
        await reserve(admission, "weekly-only", provider="codex")

    def full(weekly_slot: str, short_slot: str) -> QuotaSnapshot:
        return snapshot.model_copy(
            update={
                "windows": (
                    window(f"codex/{weekly_slot} (10080m)", 16, WEEK, DAYS_7),
                    window(f"codex/{short_slot} (300m)", 0, SHORT, HOURS_5),
                ),
            }
        )

    feed.snapshot = full("secondary", "primary")
    await reserve(admission, "open", provider="codex")
    feed.snapshot = full("primary", "secondary")
    await reserve(admission, "swapped", provider="codex")
    assert set((await load(db, "codex")).windows) == {"codex/10080m", "codex/300m"}
    feed.snapshot = snapshot.model_copy(update={"windows": (window("unknown", 0, WEEK, DAYS_7),)})
    with pytest.raises(AdmissionDenied, match="unrecognized Codex"):
        await reserve(admission, "unknown", provider="codex")


async def test_restart_preserves_holds_until_a_new_observation(db: Database) -> None:
    feed = SimulatedFeed(claude())
    before = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    await reserve(before, "interrupted")
    await before.start_call("claude", "interrupted")
    await reserve(before, "never-launched")
    await reserve(before, "live")
    for interrupted in ("interrupted", "never-launched"):
        await db.execute(
            "INSERT INTO jobs (id, kind, title, status, created_at, ended_at, log_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (interrupted, "test", "test", "failed", NOW, NOW + 1, "test.log"),
        )

    feed.now = NOW + 2
    restarted = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    await restarted.recover()
    holds = (await load(db)).reservations
    assert "never-launched" not in holds
    assert holds["interrupted"].ended_at == feed.now
    assert holds["live"].ended_at is None

    feed.now += 1
    feed.snapshot = claude(now=feed.now, short_used=24)
    await reserve(restarted, "next")
    ledger = await load(db)
    assert set(ledger.reservations) == {"live", "next"}
    assert ledger.estimates["fix"]["5h"] == 4


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inherited process lock")
async def test_recovery_keeps_the_reservation_while_an_orphan_harness_can_spend(db: Database, tmp_path: Path) -> None:
    feed = SimulatedFeed(claude(short_used=74))
    original = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    with original.lease("orphan") as pass_fds:
        await reserve(original, "orphan")
        await original.start_call("claude", "orphan")
        process = await tree.spawn(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            tmp_path,
            pass_fds=pass_fds,
        )
    try:
        await db.execute(
            "INSERT INTO jobs (id, kind, title, status, created_at, ended_at, log_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("orphan", "test", "test", "failed", NOW, NOW + 1, "test.log"),
        )
        restarted = ModelAdmission(db, feed=feed.read, clock=feed.clock)
        feed.now = NOW + 2
        await restarted.recover()
        feed.now = NOW + 3
        feed.snapshot = claude(now=feed.now, short_used=74)
        with pytest.raises(AdmissionDenied, match=r"pace.*5h"):
            await reserve(restarted, "while-running")
        assert (await load(db)).reservations["orphan"].ended_at is None
    finally:
        await process.kill()

    await restarted.recover()
    feed.now = NOW + 4
    feed.snapshot = claude(now=feed.now, short_used=76)
    with pytest.raises(AdmissionDenied, match=r"pace.*5h"):
        await reserve(restarted, "after-exit")
    assert not (await load(db)).reservations


async def test_recorded_grok_feed_reconciles_a_call_and_blocks_the_next_dispatch(db: Database) -> None:
    # A native budget.py --refresh snapshot, with the attempt timestamp removed.
    captured = QuotaSnapshot.model_validate_json(
        Path(__file__).with_name("fixtures").joinpath("grok_quota_snapshot.json").read_bytes()
    )
    [weekly] = captured.windows
    before = captured.observed_at - 10
    feed = SimulatedFeed(
        captured.model_copy(
            update={
                "observed_at": before,
                "windows": (weekly.model_copy(update={"used_percent": 70.0}),),
            }
        ),
        now=before,
    )
    admission = ModelAdmission(db, feed=feed.read, clock=feed.clock)
    await reserve(admission, "run", provider="grok")
    feed.now += 1
    await admission.finish("grok", "run")

    feed.now = captured.observed_at
    feed.snapshot = captured
    with pytest.raises(AdmissionDenied, match="ceiling or interactive reserve"):
        await reserve(admission, "at-limit", provider="grok")
    ledger = await load(db, "grok")
    assert ledger.estimates == {"fix": {"Weekly": 30}}
    assert ledger.windows["Weekly"].booked == 100
    assert not ledger.reservations

    reset = weekly.resets_at + 60
    feed.now = reset
    feed.snapshot = captured.model_copy(
        update={
            "observed_at": reset,
            "windows": (window("Weekly", 0, weekly.resets_at + DAYS_7, DAYS_7),),
        }
    )
    with pytest.raises(AdmissionDenied, match="pace"):
        await reserve(admission, "early", provider="grok")
    feed.snapshot = captured.model_copy(update={"observed_at": reset, "windows": ()})
    with pytest.raises(AdmissionDenied, match="missing Grok subscription"):
        await reserve(admission, "unknown", provider="grok")


async def test_native_feed_adapter_reads_the_refreshed_account_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    usage = tmp_path / ".agents" / "usage"
    state = usage / "state"
    state.mkdir(parents=True)
    script = usage / "budget.py"
    raw = claude().model_dump_json()
    script.write_text(
        f"import json, sys, time\nfrom pathlib import Path\nassert sys.argv[1:] == ['--refresh']\n"
        f"value = json.loads({raw!r})\nvalue['observed_at'] = time.time()\n"
        "Path(__file__).with_name('state').joinpath('claude.json').write_text(json.dumps(value))\n",
        encoding="utf-8",
    )
    assert abs((await refresh_usage("claude")).observed_at - time.time()) < 5

    script.write_text("raise SystemExit(1)\n", encoding="utf-8")
    with pytest.raises(AdmissionDenied, match="refresh failed"):
        await refresh_usage("claude")
    script.write_text("", encoding="utf-8")
    with pytest.raises(AdmissionDenied, match="did not return a fresh observation"):
        await refresh_usage("claude")
    (state / "claude.json").write_text('{"windows": null}', encoding="utf-8")
    with pytest.raises(AdmissionDenied, match="missing or invalid"):
        await refresh_usage("claude")


@pytest.mark.parametrize("kwargs", [{"ceiling_percent": 10}, {"initial_call_percent": 0}, {"ceiling_percent": 101}])
def test_quota_settings_cannot_create_invalid_limits(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        QuotaPolicy(**kwargs)


def test_executable_uses_the_machine_provider_path_or_native_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".agents"
    home.mkdir()
    machine = home / "machine.json"
    monkeypatch.setattr("forge_dashboard.services.admission.shutil.which", lambda _name: sys.executable)
    assert provider_executable("grok") == sys.executable
    machine.write_text('{"providers":{"claude":"relative"}}', encoding="utf-8")
    with pytest.raises(AdmissionDenied, match="native claude executable is unavailable"):
        provider_executable("claude")
    machine.write_text('{"providers":null}', encoding="utf-8")
    with pytest.raises(AdmissionDenied, match="configuration is invalid"):
        provider_executable("claude")
