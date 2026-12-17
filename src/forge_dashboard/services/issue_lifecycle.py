"""The dashboard-owned issue ledger shared by intake, delegation, and landing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Protocol
from weakref import WeakValueDictionary

from pydantic import BaseModel

from forge_dashboard.core.service import ActionError
from forge_dashboard.domain.issue_lifecycle import (
    IssueEvidence,
    IssueGeneration,
    IssueLifecycle,
    IssueProposal,
    IssueStage,
)
from forge_dashboard.domain.vouch import VouchSubject
from forge_dashboard.write_broker import automatic_invocation

if TYPE_CHECKING:
    from forge_dashboard.core.runtime import Runtime
    from forge_dashboard.github.fetch import IssueMirror
    from forge_dashboard.services.automation import AutomationService

ACTIVE_STAGES = frozenset({IssueStage.QUEUED, IssueStage.IN_PROGRESS})


class IssueHistoryUnavailable(ActionError):
    def __init__(self) -> None:
        super().__init__("Issue lifecycle requires authenticated GitHub edit and timeline history", 409)


class IssueSource(Protocol):
    async def issue_repository(self, project_id: str) -> str: ...

    async def issue_snapshot(
        self, project_id: str, number: int, *, expected_repo: str | None = None, essential: bool = True
    ) -> tuple[str, VouchSubject]: ...

    async def issue_pull_landed(
        self, project_id: str, repo: str, pull_url: str, source_sha: str, base: str
    ) -> bool: ...

    async def issue_mirror(self, project_id: str, repo: str | None = None) -> IssueMirror: ...

    async def publish_council_proposal(
        self,
        project_id: str,
        ref: IssueGeneration,
        comment: str,
        *,
        close: bool,
        approved: bool,
        before_write: Callable[[bool], Awaitable[None]],
    ) -> None: ...


class TrackedIssue(BaseModel):
    evidence: IssueEvidence
    lifecycle: IssueLifecycle
    close_requested: bool = False
    retry_at: float | None = None


class IssueLifecycleStore:
    def __init__(
        self,
        runtime: Runtime,
        source: IssueSource,
        automation: AutomationService | None,
        has_landed: Callable[[str, IssueLifecycle], Awaitable[bool]],
    ) -> None:
        self._runtime = runtime
        self._source = source
        self._automation = automation
        self._has_landed = has_landed
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def observe(
        self, project_id: str, number: int, *, repo: str, essential: bool = True, check_landing: bool = False
    ) -> AsyncIterator[tuple[TrackedIssue, VouchSubject]]:
        """Serialize reads and transitions for the same issue across project checkouts."""
        repo = repo.lower()
        async with self.lock(repo, number):
            _, snapshot = await self._source.issue_snapshot(project_id, number, expected_repo=repo, essential=essential)
            evidence = IssueEvidence.from_subject(snapshot)
            if evidence is None:
                raise IssueHistoryUnavailable()
            current = await self.get(repo, number)
            if current is None:
                current = await self._new_generation(repo, number, 1, evidence)
            else:
                current = await self._reconcile(current, evidence, project_id, check_landing=check_landing)
            yield current, snapshot

    async def _new_generation(self, repo: str, number: int, generation: int, evidence: IssueEvidence) -> TrackedIssue:
        return await self.save(
            TrackedIssue(
                evidence=evidence,
                lifecycle=IssueLifecycle(
                    ref=IssueGeneration(repo=repo, number=number, generation=generation),
                    stage=IssueStage.UNTRUSTED if evidence.open else IssueStage.CLOSED,
                ),
            )
        )

    async def _reconcile(
        self, tracked: TrackedIssue, evidence: IssueEvidence, project_id: str, *, check_landing: bool
    ) -> TrackedIssue:
        issue = tracked.lifecycle
        changes = evidence.change_count(tracked.evidence)
        only_closed = (
            tracked.evidence.open
            and not evidence.open
            and tracked.evidence.model_copy(update={"open": False}) == evidence
        )
        if (
            issue.stage is IssueStage.IN_PROGRESS
            and (only_closed or (check_landing and not changes))
            and await self._has_landed(project_id, issue)
        ):
            return await self.set_stage(tracked.model_copy(update={"evidence": evidence}), IssueStage.DONE)
        if issue.stage in (IssueStage.DONE, IssueStage.CLOSED) and only_closed:
            return await self.save(tracked.model_copy(update={"evidence": evidence}))
        if issue.stage is IssueStage.PROPOSED and tracked.close_requested and only_closed:
            observed = tracked.model_copy(update={"evidence": evidence, "close_requested": False})
            return await self.set_stage(
                observed,
                IssueStage.CLOSED,
                failure="GitHub shows this issue closed. Council's close result is unconfirmed.",
            )
        if changes:
            ref = issue.ref
            return await self._new_generation(ref.repo, ref.number, ref.generation + changes, evidence)
        return tracked

    def lock(self, repo: str, number: int) -> asyncio.Lock:
        key = f"{repo}#{number}"
        return self._locks.setdefault(key, asyncio.Lock())

    async def get(self, repo: str, number: int) -> TrackedIssue | None:
        value = await self._runtime.db.kv_get(f"issue-lifecycle:{repo}", str(number))
        return TrackedIssue.model_validate(value) if value is not None else None

    async def list(self, repo: str) -> list[TrackedIssue]:
        values = await self._runtime.db.kv_all(f"issue-lifecycle:{repo}")
        return [TrackedIssue.model_validate(value) for value in values.values()]

    async def save(self, tracked: TrackedIssue) -> TrackedIssue:
        ref = tracked.lifecycle.ref
        await self._runtime.db.kv_put(f"issue-lifecycle:{ref.repo}", str(ref.number), tracked.model_dump(mode="json"))
        return tracked

    async def set_stage(self, tracked: TrackedIssue, stage: IssueStage, **fields: object) -> TrackedIssue:
        lifecycle = tracked.lifecycle.model_copy(update={"stage": stage, **fields})
        return await self.save(tracked.model_copy(update={"lifecycle": lifecycle}))

    async def begin_investigation(self, tracked: TrackedIssue) -> TrackedIssue:
        self.require_stage(tracked, IssueStage.UNTRUSTED)
        return await self.set_stage(tracked, IssueStage.INVESTIGATING, failure=None)

    async def propose(self, tracked: TrackedIssue, ref: IssueGeneration, proposal: IssueProposal) -> TrackedIssue:
        self.require_generation(tracked, ref)
        self.require_stage(tracked, IssueStage.INVESTIGATING)
        return await self.set_stage(tracked, IssueStage.PROPOSED, proposal=proposal, job_id=None, failure=None)

    async def apply_proposal(self, tracked: TrackedIssue, ref: IssueGeneration) -> TrackedIssue:
        self.require_generation(tracked, ref)
        self.require_stage(tracked, IssueStage.PROPOSED)
        assert tracked.lifecycle.proposal is not None
        stage = IssueStage.CLOSED if tracked.lifecycle.proposal.disposition == "close" else IssueStage.TRIAGED
        return await self.set_stage(tracked, stage)

    async def triage(self, tracked: TrackedIssue) -> TrackedIssue:
        if tracked.lifecycle.stage is IssueStage.UNTRUSTED:
            tracked = await self.begin_investigation(tracked)
            tracked = await self.propose(
                tracked,
                tracked.lifecycle.ref,
                IssueProposal(summary="Issue selected for implementation", disposition="triage"),
            )
            tracked = await self.apply_proposal(tracked, tracked.lifecycle.ref)
        return tracked

    async def owner_may_queue(self, repo: str, snapshot: VouchSubject) -> bool:
        policy = self._automation.policy_for_repo(repo) if self._automation is not None else None
        return (
            policy is not None
            and policy.allows_automatic("queue-issue")
            and await self.owner_authored(repo, snapshot, policy.owner)
            and self._automation is not None
            and self._automation.policy_for_repo(repo) == policy
        )

    async def owner_authored(self, repo: str, snapshot: VouchSubject, owner: str) -> bool:
        if (snapshot.author or "").lower() != owner:
            return False
        if snapshot.edits is None or snapshot.edits_has_more or not snapshot.timeline_complete:
            return False
        if any(edit.editor != owner for edit in snapshot.edits):
            return False
        if any(event.event == "renamed" and event.actor != owner for event in snapshot.timeline):
            return False
        # Check pending first so an intervening recovery is visible to the receipt lookup.
        unresolved_origin = await self._runtime.writes.may_be_pending_agent_issue(repo, snapshot)
        dashboard_created = await self._runtime.writes.was_created_by_dashboard(repo, snapshot.number, snapshot.body)
        return not dashboard_created and not unresolved_origin

    @staticmethod
    def require_generation(tracked: TrackedIssue, ref: IssueGeneration) -> None:
        if tracked.lifecycle.ref != ref:
            raise ActionError(f"Issue #{ref.number} changed since generation {ref.generation}", 409)

    @staticmethod
    def require_stage(tracked: TrackedIssue, *stages: IssueStage) -> None:
        if tracked.lifecycle.stage not in stages:
            raise ActionError(f"Issue #{tracked.lifecycle.ref.number} is {tracked.lifecycle.stage.value}", 409)

    @staticmethod
    def require_maintainer() -> None:
        if automatic_invocation.get():
            raise ActionError("Issue delegation requires maintainer approval", 403)
