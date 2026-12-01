"""Opt-in automatic pickup of verified `vouched` GitHub issues onto local review branches.

Each candidate issue is fetched atomically against the repository's live git
origin and verified against the maintainer-owned `AutomationService` policy
(never repo files): the issue must be open, the active vouch label must come
from a trusted voucher, no untrusted actor may have edited the body or title
since vouching, and only edit-verified trusted-voucher comments enter the agent
brief. Dispatch keys are persisted independently of skip records before job
submission, policy/origin/vouch state are revalidated right before execution,
and unattended work runs with stripped credentials strictly on local review
branches (never pushing, opening a PR, or merging).
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, ClassVar, Literal, override

from pydantic import BaseModel, Field

from forge_dashboard.core.events import Event, Severity
from forge_dashboard.core.service import ActionError, JobRef, NoInput, ProjectRef, Service, action
from forge_dashboard.core.ui import ui
from forge_dashboard.domain.vouch import (
    VouchReason,
    VouchSubject,
    VouchVerdict,
    evaluate_vouch,
    render_vouched_instructions,
)
from forge_dashboard.github.client import NotFoundError, RateLimitedError, UnavailableError
from forge_dashboard.github.fetch import RepoSnapshot
from forge_dashboard.github.models import IssueRef
from forge_dashboard.github.remote import origin_github_slug
from forge_dashboard.services.agents import AgentsConfig, AgentsService, IssueAlreadyDispatched, provider_route_of
from forge_dashboard.services.automation import AutomationService, ModelAdmissionError, RepoAutomationPolicy
from forge_dashboard.services.github import GitHubService
from forge_dashboard.services.projects import ProjectRecord, ProjectsService
from forge_dashboard.write_broker import automatic_invocation

if TYPE_CHECKING:
    from forge_dashboard.core.runtime import Runtime

KV_NAMESPACE = "vouched_pickups"
KV_DISPATCHED = "vouched_dispatched"
MAX_RECORDS_SHOWN = 50
QUOTA_ROUTE_UNAVAILABLE = (
    "Automatic model calls require a quota-backed sandbox route. Use Scan vouched issues to run manually."
)
PickupStatus = Literal["dispatched", "skipped"]


class VouchedPickupRecord(BaseModel):
    """Persisted UI history outcome for one vouched issue candidate."""

    repo: str = Field(json_schema_extra=ui(format="code"))
    project_id: str = Field(json_schema_extra=ui(short_label="project"))
    issue_number: int = Field(json_schema_extra=ui(short_label="#"))
    issue_title: str
    status: PickupStatus = Field(json_schema_extra=ui(format="badge", tones={"dispatched": "info", "skipped": "warn"}))
    reason: VouchReason = Field(json_schema_extra=ui(format="badge"))
    vouched_by: str | None = None
    vouch_key: str | None = Field(None, json_schema_extra=ui(hidden=True))
    job_id: str | None = Field(None, json_schema_extra=ui(format="code"))
    detail: str = ""
    updated_at: float = Field(json_schema_extra=ui(format="relative-time", short_label="updated"))


class VouchedState(BaseModel):
    records: list[VouchedPickupRecord] = Field(
        default_factory=list,
        json_schema_extra=ui(columns=["project_id", "issue_number", "status", "reason", "vouched_by", "updated_at"]),
    )


class PickupsInput(BaseModel):
    project_id: str | None = Field(None, json_schema_extra=ui(bind="project"))
    limit: int = Field(50, ge=1, le=200)


class Pickups(BaseModel):
    records: list[VouchedPickupRecord] = Field(
        json_schema_extra=ui(columns=["project_id", "issue_number", "status", "reason", "vouched_by", "updated_at"])
    )


class VouchCheckResult(BaseModel):
    """Inspection result for one issue or PR against the repository's vouch policy."""

    repo: str = Field(json_schema_extra=ui(format="code"))
    number: int
    is_pull_request: bool
    policy_enabled: bool
    auto_pickup_allowed: bool
    verdict: VouchVerdict


class VouchScanResult(BaseModel):
    """Summary of scanning one project's open vouched issues."""

    project_id: str
    repo: str | None = None
    dispatched: int = 0
    skipped: int = 0
    already_dispatched: int = 0
    records: list[VouchedPickupRecord] = Field(default_factory=list)


class VouchedIssueDispatched(Event):
    type: ClassVar[str] = "vouched.dispatched"
    persist: ClassVar[bool] = True
    repo: str
    number: int
    vouched_by: str
    vouch_key: str
    job_id: str

    def title(self) -> str:
        return f"Picked up vouched issue #{self.number} ({self.repo})"

    def severity(self) -> Severity:
        return "info"

    def dedupe_key(self) -> str:
        return f"vouched-dispatched:{self.repo}:{self.number}:{self.vouch_key}"


class VouchedIssueSkipped(Event):
    type: ClassVar[str] = "vouched.skipped"
    persist: ClassVar[bool] = True
    repo: str
    number: int
    reason: VouchReason
    detail: str

    def title(self) -> str:
        return f"Skipped vouched issue #{self.number}: {self.reason}"

    def severity(self) -> Severity:
        return "warning"

    def dedupe_key(self) -> str:
        return f"vouched-skipped:{self.repo}:{self.number}:{self.reason}"


def _history_key(repo: str, number: int) -> str:
    return f"{repo.lower()}#{number}"


def _dispatch_key(repo: str, number: int, vouch_key: str) -> str:
    return f"{repo.lower()}#{number}#{vouch_key}"


def _is_transient_preflight_error(error: BaseException) -> bool:
    """Whether a pre-worktree failure is transient (network/rate-limit/cancellation) and safely retryable."""
    if isinstance(error, (asyncio.CancelledError, UnavailableError, RateLimitedError, OSError, ModelAdmissionError)):
        return True
    if isinstance(error.__cause__, (UnavailableError, RateLimitedError, OSError)):
        return True
    return isinstance(error, ActionError) and error.status in (429, 503, 504)


class VouchedPickupService(Service[NoInput, VouchedState]):
    id = "vouched"
    title = "Vouched pickup"
    description = "Verifies vouched GitHub issues against maintainer policy and queues local branch runs."
    Config = NoInput
    State = VouchedState
    events = (VouchedIssueDispatched, VouchedIssueSkipped)

    def __init__(
        self,
        runtime: Runtime,
        projects: ProjectsService,
        automation: AutomationService,
        github: GitHubService,
        agents: AgentsService,
    ) -> None:
        super().__init__(runtime)
        self._projects = projects
        self._automation = automation
        self._github = github
        self._agents = agents
        self._in_flight: set[str] = set()
        github.add_snapshot_listener(self._on_snapshot)

    @override
    async def start(self) -> None:
        await self._refresh_state()

    async def _all_records(self) -> list[VouchedPickupRecord]:
        stored = await self.runtime.db.kv_all(KV_NAMESPACE)
        records = [VouchedPickupRecord.model_validate(value) for value in stored.values()]
        return sorted(records, key=lambda item: (-item.updated_at, item.repo, item.issue_number))

    async def _refresh_state(self) -> None:
        self.update_state(records=(await self._all_records())[:MAX_RECORDS_SHOWN])

    async def _is_dispatched(self, repo: str, number: int, vouch_key: str) -> bool:
        return (await self.runtime.db.kv_get(KV_DISPATCHED, _dispatch_key(repo, number, vouch_key))) is not None

    async def _reserve_dispatch(self, repo: str, number: int, vouch_key: str) -> None:
        await self.runtime.db.kv_put(
            KV_DISPATCHED,
            _dispatch_key(repo, number, vouch_key),
            {"repo": repo.lower(), "number": number, "vouch_key": vouch_key, "status": "reserved", "at": time.time()},
        )

    async def _record_dispatched_job(self, repo: str, number: int, vouch_key: str, job_id: str) -> bool:
        key = _dispatch_key(repo, number, vouch_key)
        previous = await self.runtime.db.kv_get(KV_DISPATCHED, key)
        if previous is None:
            return False
        return await self.runtime.db.kv_compare_and_set(
            KV_DISPATCHED,
            key,
            previous,
            {
                "repo": repo.lower(),
                "number": number,
                "vouch_key": vouch_key,
                "status": "dispatched",
                "job_id": job_id,
                "at": time.time(),
            },
        )

    async def _release_dispatch(self, repo: str, number: int, vouch_key: str) -> None:
        await self.runtime.db.kv_delete(KV_DISPATCHED, _dispatch_key(repo, number, vouch_key))

    async def _save_history(self, record: VouchedPickupRecord) -> None:
        await self.runtime.db.kv_put(
            KV_NAMESPACE, _history_key(record.repo, record.issue_number), record.model_dump(mode="json")
        )
        await self._refresh_state()

    async def _on_snapshot(self, record: ProjectRecord, slug: str, _snapshot: RepoSnapshot) -> None:
        policy = await self._automation.policy_for_project(record)
        if policy is None or policy.repo != slug.lower() or not policy.allows_vouched_pickup():
            return
        issues = await self._github.open_issues_with_label(
            record.id, policy.vouched_label, expected_repo=policy.repo, essential=False
        )
        if issues:
            await self._process_numbers(record, policy.repo, [issue.number for issue in issues], essential=False)

    async def _record_skip(
        self,
        record: ProjectRecord,
        repo: str,
        number: int,
        title: str,
        reason: VouchReason,
        detail: str,
        *,
        vouched_by: str | None = None,
        vouch_key: str | None = None,
    ) -> VouchedPickupRecord:
        entry = VouchedPickupRecord(
            repo=repo,
            project_id=record.id,
            issue_number=number,
            issue_title=title,
            status="skipped",
            reason=reason,
            vouched_by=vouched_by,
            vouch_key=vouch_key,
            detail=detail,
            updated_at=time.time(),
        )
        await self._save_history(entry)
        self.publish(VouchedIssueSkipped(project_id=record.id, repo=repo, number=number, reason=reason, detail=detail))
        return entry

    async def _process_numbers(
        self,
        record: ProjectRecord,
        expected_repo: str,
        numbers: list[int],
        *,
        essential: bool,
    ) -> VouchScanResult:
        dispatched = 0
        skipped = 0
        already = 0
        touched: list[VouchedPickupRecord] = []
        automatic = not essential or automatic_invocation.get()
        for number in numbers:
            # Re-read the live policy before every item so a mid-scan disable or voucher removal applies immediately.
            policy = await self._automation.policy_for_project(record)
            if policy is None or policy.repo != expected_repo.lower() or not policy.allows_vouched_pickup():
                break
            flight_key = _history_key(policy.repo, number)
            if flight_key in self._in_flight:
                already += 1
                continue
            self._in_flight.add(flight_key)
            try:
                try:
                    subject = await self._github.vouch_subject(
                        record.id, number, expected_repo=policy.repo, essential=essential
                    )
                except ActionError as error:
                    # Skip an item that disappeared (deleted/transferred/converted) between discovery and lookup,
                    # while still propagating repository-level 404s (e.g. a renamed or missing repo).
                    cause = error.__cause__
                    repo_missing = isinstance(cause, NotFoundError) and cause.resource == "repository"
                    if error.status == 404 and not repo_missing:
                        self.runtime.log.info(
                            "vouched pickup skipped %s#%s: disappeared before verification", policy.repo, number
                        )
                        skipped += 1
                        continue
                    raise
                verdict = evaluate_vouch(subject, policy)
                if not verdict.approved:
                    entry = await self._record_skip(
                        record,
                        policy.repo,
                        number,
                        subject.title,
                        verdict.reason,
                        verdict.detail,
                        vouched_by=verdict.vouched_by,
                        vouch_key=verdict.vouch_key,
                    )
                    skipped += 1
                    touched.append(entry)
                    continue

                assert verdict.vouch_key is not None and verdict.vouched_by is not None
                if await self._is_dispatched(policy.repo, number, verdict.vouch_key):
                    already += 1
                    continue

                active_route = self._agents.active_provider_route()
                use_subscription = automatic and self._agents.config.uses_builtin_issue_model()
                quota_unavailable = use_subscription and not self._agents.supports_issue_subscription(
                    policy.provider_route
                )
                if active_route != policy.provider_route or quota_unavailable:
                    reason: VouchReason = "quota-route-unavailable" if quota_unavailable else "provider-route-mismatch"
                    detail = (
                        QUOTA_ROUTE_UNAVAILABLE
                        if quota_unavailable
                        else f"Repository requires provider route {policy.provider_route!r}, "
                        f"but the configured harness serves {active_route or 'unknown'!r}."
                    )
                    entry = await self._record_skip(
                        record,
                        policy.repo,
                        number,
                        subject.title,
                        reason,
                        detail,
                        vouched_by=verdict.vouched_by,
                        vouch_key=verdict.vouch_key,
                    )
                    skipped += 1
                    touched.append(entry)
                    continue

                # Persist the immutable dispatch key BEFORE submitting the job so a crash or later skip cannot
                # trigger duplicate execution of the same vouch event.
                await self._reserve_dispatch(policy.repo, number, verdict.vouch_key)
                try:
                    job = await self._dispatch_verified(
                        record, policy.repo, subject, verdict, automatic=automatic, use_subscription=use_subscription
                    )
                except IssueAlreadyDispatched:
                    await self._release_dispatch(policy.repo, number, verdict.vouch_key)
                    already += 1
                    continue
                except BaseException:
                    await self._release_dispatch(policy.repo, number, verdict.vouch_key)
                    raise
                if not await self._record_dispatched_job(policy.repo, number, verdict.vouch_key, job.job_id):
                    continue

                entry = VouchedPickupRecord(
                    repo=policy.repo,
                    project_id=record.id,
                    issue_number=number,
                    issue_title=subject.title,
                    status="dispatched",
                    reason="vouched",
                    vouched_by=verdict.vouched_by,
                    vouch_key=verdict.vouch_key,
                    job_id=job.job_id,
                    detail=verdict.detail,
                    updated_at=time.time(),
                )
                await self._save_history(entry)
                self.publish(
                    VouchedIssueDispatched(
                        project_id=record.id,
                        repo=policy.repo,
                        number=number,
                        vouched_by=verdict.vouched_by,
                        vouch_key=verdict.vouch_key,
                        job_id=job.job_id,
                    )
                )
                dispatched += 1
                touched.append(entry)
            finally:
                self._in_flight.discard(flight_key)
        return VouchScanResult(
            project_id=record.id,
            repo=expected_repo.lower(),
            dispatched=dispatched,
            skipped=skipped,
            already_dispatched=already,
            records=touched,
        )

    async def _dispatch_verified(
        self,
        record: ProjectRecord,
        expected_repo: str,
        subject: VouchSubject,
        verdict: VouchVerdict,
        *,
        automatic: bool,
        use_subscription: bool,
    ) -> JobRef:
        instructions = render_vouched_instructions(subject, verdict)
        verified_subject: VouchSubject = subject

        def require_live_policy(config_snapshot: AgentsConfig) -> RepoAutomationPolicy:
            if automatic and config_snapshot.uses_builtin_issue_model() != use_subscription:
                raise ModelAdmissionError(QUOTA_ROUTE_UNAVAILABLE, status=409)
            live_policy = self._automation.policy_for_repo(expected_repo)
            if live_policy is None or not live_policy.allows_vouched_pickup():
                raise ActionError(f"vouched auto-pickup was disabled for {expected_repo} while queued", status=409)
            if use_subscription and not self._agents.supports_issue_subscription(live_policy.provider_route):
                raise ModelAdmissionError(QUOTA_ROUTE_UNAVAILABLE, status=409)
            if provider_route_of(config_snapshot) != live_policy.provider_route:
                raise ActionError(
                    f"harness route no longer matches policy route {live_policy.provider_route!r}", status=409
                )
            return live_policy

        def verify_authorized(candidate: VouchSubject, config_snapshot: AgentsConfig) -> None:
            live_policy = require_live_policy(config_snapshot)
            live_verdict = evaluate_vouch(candidate, live_policy)
            if not live_verdict.approved:
                raise ActionError(
                    f"vouch for #{subject.number} is no longer valid ({live_verdict.reason}): {live_verdict.detail}",
                    status=409,
                )
            if (
                live_verdict.vouch_key != verdict.vouch_key
                or candidate.title != subject.title
                or candidate.body != subject.body
                or live_verdict.trusted_comments != verdict.trusted_comments
            ):
                raise ActionError(f"issue #{subject.number} content or vouch changed while queued", status=409)

        async def revalidate_before_start(config_snapshot: AgentsConfig) -> None:
            nonlocal verified_subject
            live_origin = await origin_github_slug(record.path)
            if live_origin is None or live_origin.lower() != expected_repo.lower():
                raise ActionError(f"origin changed from {expected_repo!r} before job started", status=409)
            verify_authorized(verified_subject, config_snapshot)
            live_subject = await self._github.vouch_subject(
                record.id, subject.number, expected_repo=expected_repo, essential=True
            )
            # Re-read policy synchronously after awaiting GitHub so any disable/route/voucher/label change
            # during the request aborts before the worktree is created.
            verify_authorized(live_subject, config_snapshot)
            verified_subject = live_subject

        def assert_still_allowed(config_snapshot: AgentsConfig) -> None:
            verify_authorized(verified_subject, config_snapshot)

        async def on_preflight_abort(error: BaseException) -> None:
            if verdict.vouch_key is not None and _is_transient_preflight_error(error):
                await self._release_dispatch(expected_repo, subject.number, verdict.vouch_key)

        assert verdict.vouch_key is not None
        return await self._agents.delegate_verified_issue(
            record,
            expected_repo,
            subject,
            verdict.vouch_key,
            instructions=instructions,
            use_subscription=use_subscription,
            before_start=revalidate_before_start,
            assert_still_allowed=assert_still_allowed,
            on_preflight_abort=on_preflight_abort,
        )

    async def _policy_for(self, record: ProjectRecord) -> RepoAutomationPolicy:
        policy = await self._automation.policy_for_project(record)
        if policy is None:
            raise ActionError(f"no automation policy configured for {record.id}", status=409)
        return policy

    @action(title="Scan vouched issues")
    async def scan(self, request: ProjectRef) -> VouchScanResult:
        """Scan open issues carrying the repo's vouched label and queue verified ones on local branches."""
        record = self._projects.record(request.project_id)
        policy = await self._policy_for(record)
        if not policy.allows_vouched_pickup():
            raise ActionError(
                f"vouched auto-pickup is disabled for {policy.repo}; enable automation and 'queue-issue' in Settings",
                status=409,
            )
        issues = await self._github.open_issues_with_label(
            record.id, policy.vouched_label, expected_repo=policy.repo, essential=True
        )
        return await self._process_numbers(record, policy.repo, [issue.number for issue in issues], essential=True)

    @action(title="Check issue vouch", query=True)
    async def check_issue(self, request: IssueRef) -> VouchCheckResult:
        """Evaluate whether one GitHub issue passes the repository's vouch policy."""
        record = self._projects.record(request.project_id)
        policy = await self._policy_for(record)
        subject = await self._github.vouch_subject(
            record.id, request.number, expected_repo=policy.repo, is_pull_request=False, essential=True
        )
        return VouchCheckResult(
            repo=policy.repo,
            number=request.number,
            is_pull_request=subject.is_pull_request,
            policy_enabled=policy.enabled,
            auto_pickup_allowed=policy.allows_vouched_pickup(),
            verdict=evaluate_vouch(subject, policy),
        )

    @action(title="Check pull request vouch", query=True)
    async def check_pull(self, request: IssueRef) -> VouchCheckResult:
        """Evaluate whether one GitHub pull request passes the repository's vouch and head-SHA guards."""
        record = self._projects.record(request.project_id)
        policy = await self._policy_for(record)
        subject = await self._github.vouch_subject(
            record.id, request.number, expected_repo=policy.repo, is_pull_request=True, essential=True
        )
        return VouchCheckResult(
            repo=policy.repo,
            number=request.number,
            is_pull_request=True,
            policy_enabled=policy.enabled,
            auto_pickup_allowed=policy.allows_vouched_pickup(),
            verdict=evaluate_vouch(subject, policy),
        )

    @action(title="Vouched pickup history", query=True)
    async def pickups(self, request: PickupsInput) -> Pickups:
        """Recent vouched pickup and skip decisions, newest first."""
        records = await self._all_records()
        if request.project_id is not None:
            records = [item for item in records if item.project_id == request.project_id]
        return Pickups(records=records[: request.limit])
