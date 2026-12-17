"""Authorize, journal, and reconcile remote writes at their dispatch boundary."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal
from weakref import WeakValueDictionary

from pydantic import BaseModel, JsonValue

from forge_dashboard import gitops, landing
from forge_dashboard.core.service import ActionError
from forge_dashboard.domain.agent_issue import (
    MAX_AGENT_ISSUE_DEPTH,
    AgentIssueOrigin,
    AgentIssueReport,
    LandedIssueProvenance,
)
from forge_dashboard.github.client import (
    REQUEST_TIMEOUT_S,
    GitHubClient,
    GitHubError,
    UnexpectedResponseError,
    validate_payload,
)
from forge_dashboard.github.payloads import IssuePayload, RunPayload
from forge_dashboard.github.remote import origin_github_slug, parse_github_slug
from forge_dashboard.process import tree
from forge_dashboard.services.automation import AutomationAction, AutomationService

if TYPE_CHECKING:
    from sqlite3 import Row

    from forge_dashboard.core.runtime import Runtime
    from forge_dashboard.domain.vouch import VouchSubject

request_intent: ContextVar[str | None] = ContextVar("remote_write_intent", default=None)
automatic_invocation: ContextVar[bool] = ContextVar("automatic_invocation", default=False)
Approval = Literal["explicit", "policy", "denied"]
Phase = Literal["started", "done", "failed"]
GitHubAction = Literal[
    "create-issue", "comment", "close-issue", "reopen-issue", "set-labels", "rerun-failed-jobs", "open-pull-request"
]
_GITHUB_ROUTES: Mapping[GitHubAction, tuple[Literal["POST", "PUT", "PATCH"], str, str | None]] = {
    "create-issue": ("POST", "/issues", "number"),
    "comment": ("POST", "/issues/{number}/comments", "id"),
    "close-issue": ("PATCH", "/issues/{number}", None),
    "reopen-issue": ("PATCH", "/issues/{number}", None),
    "set-labels": ("PUT", "/issues/{number}/labels", None),
    "rerun-failed-jobs": ("POST", "/actions/runs/{number}/rerun-failed-jobs", None),
    "open-pull-request": ("POST", "/pulls", "number"),
}
_GITHUB_CLOCK_SKEW = timedelta(minutes=5)


@contextmanager
def write_scope(key: str | None, *, automatic: bool | None = None) -> Iterator[None]:
    intent = request_intent.set(key)
    origin = automatic_invocation.set(automatic) if automatic is not None else None
    try:
        yield
    finally:
        request_intent.reset(intent)
        if origin is not None:
            automatic_invocation.reset(origin)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class _Intent:
    action: AutomationAction
    destination: str
    target: str
    key: str
    fingerprint: str

    @classmethod
    def make(
        cls, action: AutomationAction, destination: str, target: str, payload: object, scope: str | None = None
    ) -> _Intent:
        fingerprint = _digest([action, destination, target, payload])
        key = request_intent.get()
        identity = _digest([action, scope, key]) if key is not None and scope is not None else fingerprint
        return cls(action, destination, target, identity, fingerprint)

    @property
    def marker(self) -> str:
        return f"<!-- forge-dashboard-write:{self.key} -->"


class _IssueCreator(BaseModel):
    id: int


class _AgentIssueWrite(BaseModel, frozen=True):
    origin: AgentIssueOrigin
    creator_id: int


def _agent_provenance(origin: AgentIssueOrigin) -> str:
    if origin.landing is not None:
        return (
            f"Reported by Forge Dashboard post-merge review `{origin.run_id}` for "
            f"#{origin.parent_number} (generation {origin.landing.parent_generation}), "
            f"landed commits `{origin.landing.base_sha}` to `{origin.sha}`.\n\n"
        )
    report = f"Reported by Forge Dashboard run `{origin.run_id}` at commit `{origin.sha}`."
    if origin.parent_number is not None:
        report += f" Found while working on #{origin.parent_number}."
    return report + "\n\n"


@dataclass(frozen=True)
class _IssueRecovery:
    issue: IssuePayload | None
    candidates: set[int]


class AgentIssueDepthLimit(ActionError):
    """A confirmed lineage cannot generate another report."""


@dataclass(frozen=True)
class _PushPlan:
    checkout: Path
    remote: str
    ref: str
    sha: str
    lease_ref: str | None
    fetch_mappings: tuple[str, ...]
    untrusted: bool

    def intent(self, url: str) -> _Intent:
        slug = parse_github_slug(url)
        identity = slug.lower() if slug is not None else f"git:{_digest([self.checkout.as_posix(), url])}"
        return _Intent.make("push", identity, f"{self.ref}@{self.sha}", self.lease_ref is not None)


class WriteBroker:
    """The only dispatcher for dashboard-owned GitHub mutations and git pushes."""

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _lock(self, destination: str) -> asyncio.Lock:
        return self._locks.setdefault(destination, asyncio.Lock())

    @staticmethod
    def _landing_intent(source: landing.IssueLandingSource) -> _Intent:
        return _Intent(
            "merge-branch",
            source.issue.repo,
            f"refs/heads/{source.target}",
            _digest(["issue-landing", source.run_id]),
            _digest(source.model_dump(mode="json")),
        )

    def _landing_lock(self, source: landing.IssueLandingSource) -> asyncio.Lock:
        return self._lock(f"issue-landing:{source.git_dir}:refs/heads/{source.target}")

    async def issue_landing_receipt(self, run_id: int) -> landing.IssueLandingReceipt | None:
        """Return confirmed evidence for downstream consumers, including after branch cleanup."""
        row = await self._runtime.db.fetch_committed_one(
            "SELECT evidence FROM remote_write_audit WHERE intent = ? AND phase = 'done' ORDER BY id DESC LIMIT 1",
            (_digest(["issue-landing", run_id]),),
        )
        return landing.IssueLandingReceipt.model_validate_json(row["evidence"]) if row is not None else None

    async def issue_landings(self, project_id: str, repo: str) -> list[landing.IssueLandingReceipt]:
        """List confirmed landings for the repository and the checkout that landed them."""
        rows = await self._runtime.db.fetch_all(
            "SELECT evidence FROM remote_write_audit "
            "WHERE action = 'merge-branch' AND phase = 'done' AND destination = ? "
            "AND json_extract(evidence, '$.approval.source.project_id') = ? ORDER BY id",
            (repo, project_id),
        )
        return [landing.IssueLandingReceipt.model_validate_json(row["evidence"]) for row in rows]

    async def has_issue_landing_attempt(self, run_id: int) -> bool:
        row = await self._runtime.db.fetch_one(
            "SELECT 1 FROM remote_write_audit WHERE intent = ? LIMIT 1",
            (_digest(["issue-landing", run_id]),),
        )
        return row is not None

    async def unfinished_issue_landings(self, project_id: str) -> list[landing.IssueLandingReceipt]:
        """Find attempts that may need reconciliation or cleanup, even after policy revocation."""
        rows = await self._runtime.db.fetch_all(
            "SELECT a.evidence FROM remote_write_audit AS a JOIN branch_runs AS b "
            "ON b.id = json_extract(CASE WHEN a.action = 'merge-branch' THEN a.evidence END, "
            "'$.approval.source.run_id') "
            "WHERE a.action = 'merge-branch' AND json_extract(a.evidence, '$.approval.source.project_id') = ? "
            "AND (a.phase = 'started' OR (a.phase = 'done' AND b.state = 'ready')) AND a.id = ("
            "SELECT max(id) FROM remote_write_audit WHERE intent = a.intent AND approval != 'denied') "
            "ORDER BY b.id",
            (project_id,),
        )
        return [landing.IssueLandingReceipt.model_validate_json(row["evidence"]) for row in rows]

    async def recover_issue_landing(
        self, checkout: Path, attempt: landing.IssueLandingReceipt
    ) -> landing.IssueLandingReceipt | None:
        """Reconcile a recorded attempt without granting permission to dispatch a new update."""
        source = attempt.approval.source
        intent = self._landing_intent(source)
        async with self._landing_lock(source):
            previous = await self._previous(intent)
            if previous is None or previous["evidence"] != attempt.model_dump_json():
                return None
            if await landing.git_dir(checkout) != source.git_dir:
                return None
            confirmed = previous["phase"] == "done"
            if not confirmed and await landing.confirms_issue_landing(checkout, attempt):
                await self._audit(intent, "policy", "done", evidence=previous["evidence"], receipt=source.run_id)
                confirmed = True
            await landing.release_reservation(
                checkout, landing.reservation_path(self._runtime.paths.worktrees, attempt)
            )
            return attempt if confirmed else None

    async def land_issue_branch(
        self,
        checkout: Path,
        approval: landing.IssueLandingApproval,
        *,
        owner: str,
        checks_digest: str,
        before_write: Callable[[], Awaitable[None]],
        can_dispatch: Callable[[], bool],
    ) -> landing.IssueLandingReceipt:
        """Serialize, authorize and journal one checked local ref update."""
        source = approval.source
        intent = self._landing_intent(source)

        async def confirm_repository() -> None:
            slug = await origin_github_slug(checkout)
            if slug is None or slug.lower() != intent.destination or await landing.git_dir(checkout) != source.git_dir:
                raise landing.IssueRefRejected("The issue landing repository changed", 409)

        async def authorize() -> None:
            await confirm_repository()
            settings = self._runtime.services.get(AutomationService.id)
            policy = settings.policy_for_repo(intent.destination) if isinstance(settings, AutomationService) else None
            if policy is None or policy.owner != owner or not policy.allows_issue_batch_landing() or not can_dispatch():
                raise landing.IssueRefRejected("Issue batch landing requires maintainer policy", 403)

        async with self._landing_lock(source):
            previous = await self._previous(intent)
            if previous is not None:
                if previous["phase"] == "done":
                    await confirm_repository()
                    confirmed = landing.IssueLandingReceipt.model_validate_json(previous["evidence"])
                    if (
                        confirmed.approval != approval
                        or confirmed.owner != owner
                        or confirmed.checks_digest != checks_digest
                    ):
                        raise ActionError("The issue landing receipt belongs to another approval", 409)
                    return confirmed
                if previous["phase"] != "failed":
                    raise ActionError("The previous issue landing is unconfirmed", 409)
            await authorize()
            if await landing.checkout_of(checkout, source.target) is not None:
                raise ActionError("The target is checked out and requires manual merge", 409)
            if not await landing.is_fast_forward(checkout, approval.base_sha, approval.head_sha):
                raise ActionError("The checked branch cannot fast-forward the reviewed target", 409)
            attempt = landing.IssueLandingReceipt(
                id=uuid.uuid4().hex, approval=approval, owner=owner, checks_digest=checks_digest
            )
            evidence = attempt.model_dump_json()
            await self._audit(intent, "policy", "started", evidence=evidence)

            async def confirm() -> None:
                try:
                    await before_write()
                except ActionError as error:
                    raise landing.IssueRefRejected(error.message, error.status) from error
                await authorize()

            try:
                await landing.advance_issue_ref(checkout, self._runtime.paths.worktrees, attempt, confirm)
            except landing.IssueRefRejected:
                await self._audit(intent, "policy", "failed", evidence=evidence, failure="rejected")
                raise
            if not await landing.confirms_issue_landing(checkout, attempt):
                raise ActionError("The issue landing is unconfirmed", 409)
            await self._audit(intent, "policy", "done", evidence=evidence, receipt=source.run_id)
            await landing.release_reservation(
                checkout, landing.reservation_path(self._runtime.paths.worktrees, attempt)
            )
            return attempt

    async def was_created_by_dashboard(self, repo: str, number: int, body: str) -> bool:
        """Recognize broker-created issues even if the GitHub credential belongs to the maintainer."""
        if "<!-- forge-dashboard-write:" in body:
            return True
        row = await self._runtime.db.fetch_one(
            "SELECT 1 FROM remote_write_audit WHERE destination = ? AND action = 'create-issue' "
            "AND phase = 'done' AND receipt = ? LIMIT 1",
            (repo, number),
        )
        return row is not None

    async def agent_issue_numbers(self, repo: str) -> set[int]:
        rows = await self._runtime.db.fetch_all(
            "SELECT DISTINCT receipt FROM remote_write_audit WHERE destination = ? AND action = 'create-issue' "
            "AND phase = 'done' AND evidence IS NOT NULL AND receipt IS NOT NULL",
            (repo,),
        )
        return {int(row["receipt"]) for row in rows}

    async def other_approved_issue_receipts(self, repo: str, prefix: str, run_id: str) -> list[int | None]:
        """Find earlier approved writes where a caller's source identity may have become ambiguous."""
        rows = await self._runtime.db.fetch_all(
            "SELECT evidence, receipt FROM remote_write_audit AS write "
            "WHERE destination = ? AND action = 'create-issue' AND approval = 'explicit' "
            "AND evidence IS NOT NULL AND (failure IS NULL OR failure != 'rejected') "
            "AND id = (SELECT max(id) FROM remote_write_audit WHERE intent = write.intent AND approval != 'denied')",
            (repo,),
        )
        return [
            row["receipt"]
            for row in rows
            if (prior := _AgentIssueWrite.model_validate_json(row["evidence"]).origin.run_id).startswith(prefix)
            and prior != run_id
        ]

    async def agent_issue_origin(self, repo: str, number: int) -> AgentIssueOrigin | None:
        row = await self._runtime.db.fetch_one(
            "SELECT evidence FROM remote_write_audit WHERE destination = ? AND action = 'create-issue' "
            "AND phase = 'done' AND receipt = ? ORDER BY id DESC LIMIT 1",
            (repo, number),
        )
        return (
            _AgentIssueWrite.model_validate_json(row["evidence"]).origin
            if row is not None and row["evidence"]
            else None
        )

    async def _pending_agent_writes(self, repo: str) -> list[Row]:
        return await self._runtime.db.fetch_all(
            "SELECT intent, fingerprint, target, ts, approval, evidence FROM remote_write_audit AS write "
            "WHERE destination = ? AND action = 'create-issue' AND approval IN ('explicit', 'policy') "
            "AND evidence IS NOT NULL "
            "AND (phase = 'started' OR (phase = 'failed' AND failure != 'rejected')) "
            "AND id = (SELECT max(id) FROM remote_write_audit "
            "WHERE intent = write.intent AND approval != 'denied')",
            (repo,),
        )

    async def may_be_pending_agent_issue(self, repo: str, issue: VouchSubject) -> bool:
        edited = (
            issue.last_edited_at is not None
            or bool(issue.edits)
            or any(event.event == "renamed" for event in issue.timeline)
        )
        if not edited and "<!-- forge-dashboard-write:" not in issue.body:
            return False
        for row in await self._pending_agent_writes(repo):
            intent = _Intent("create-issue", repo, row["target"], row["intent"], row["fingerprint"])
            write = _AgentIssueWrite.model_validate_json(row["evidence"])
            since, until = _recovery_window(row)
            if (
                since <= issue.created_at <= until
                and issue.author_id in (None, write.creator_id)
                and (edited or intent.marker in issue.body)
            ):
                return True
        return False

    async def recover_agent_issues(self, api: GitHubClient, repo: str, *, essential: bool = False) -> set[int]:
        """Find acknowledged GitHub creates left without a receipt by an interrupted request."""
        repo = repo.lower()
        async with self._lock(f"repo:{repo}"):
            pending: set[int] = set()
            for row in await self._pending_agent_writes(repo):
                intent = _Intent("create-issue", repo, row["target"], row["intent"], row["fingerprint"])
                result = await _find_agent_issue(api, intent, row, essential=essential)
                if result.issue is None:
                    pending.update(result.candidates)
                else:
                    approval: Approval = "explicit" if row["approval"] == "explicit" else "policy"
                    await self._audit(intent, approval, "done", evidence=row["evidence"], receipt=result.issue.number)
            return pending

    async def submit_agent_issue(
        self,
        api: GitHubClient,
        repo: str,
        report: AgentIssueReport,
        *,
        run_id: str,
        sha: str,
        parent: VouchSubject | None,
        before_write: Callable[[], Awaitable[None]],
        approved: bool = False,
    ) -> IssuePayload:
        """Submit one report per run, with policy or a maintainer's explicit approval."""
        if approved and automatic_invocation.get():
            raise ActionError("An automated call cannot approve its own issue report", 403)
        repo = repo.lower()
        if parent is not None:
            await self.recover_agent_issues(api, repo, essential=True)
        depth = await self._agent_issue_depth(repo, parent) if parent is not None else 0
        origin = AgentIssueOrigin(run_id=run_id, sha=sha, parent_number=parent.number if parent else None, depth=depth)
        return await self._submit_agent_issue(api, repo, report, origin, before_write=before_write, approved=approved)

    async def _agent_issue_depth(self, repo: str, parent: VouchSubject) -> int:
        unresolved = await self.may_be_pending_agent_issue(repo, parent)
        parent_origin = await self.agent_issue_origin(repo, parent.number)
        if parent_origin is None and unresolved:
            raise ActionError("The parent issue's agent origin is still being reconciled", 409)
        depth = parent_origin.depth + 1 if parent_origin is not None else 1
        if depth > MAX_AGENT_ISSUE_DEPTH:
            raise AgentIssueDepthLimit("Agent issue lineage reached the depth limit", 409)
        return depth

    async def submit_landed_issue(
        self,
        api: GitHubClient,
        receipt: landing.IssueLandingReceipt,
        report: AgentIssueReport,
        *,
        load_parent: Callable[[], Awaitable[VouchSubject]],
        before_write: Callable[[], Awaitable[None]],
    ) -> IssuePayload:
        """Use the landing's identity even if the original issue job has ended."""
        approval = receipt.approval
        source = approval.source
        if await self.issue_landing_receipt(source.run_id) != receipt:
            raise ActionError("The issue landing receipt is unconfirmed", 409)
        issue = source.issue
        origin = AgentIssueOrigin(
            run_id=f"post-merge:{receipt.id}",
            sha=approval.head_sha,
            parent_number=issue.number,
            depth=1,
            landing=LandedIssueProvenance(
                receipt_id=receipt.id, base_sha=approval.base_sha, parent_generation=issue.generation
            ),
        )

        async def resolve_origin() -> AgentIssueOrigin:
            parent = await load_parent()
            if parent.number != issue.number or parent.is_pull_request:
                raise ActionError("GitHub did not confirm the landed issue's parent", 409)
            return origin.model_copy(update={"depth": await self._agent_issue_depth(issue.repo, parent)})

        return await self._submit_agent_issue(
            api, issue.repo, report, origin, before_write=before_write, resolve_origin=resolve_origin
        )

    async def _submit_agent_issue(
        self,
        api: GitHubClient,
        repo: str,
        report: AgentIssueReport,
        origin: AgentIssueOrigin,
        *,
        before_write: Callable[[], Awaitable[None]],
        approved: bool = False,
        resolve_origin: Callable[[], Awaitable[AgentIssueOrigin]] | None = None,
    ) -> IssuePayload:
        path = f"/repos/{repo}/issues"
        draft: dict[str, JsonValue] = {"title": report.title, "body": report.body}
        body = {**draft, "body": f"{_agent_provenance(origin)}{report.body}"}
        require_exact_reply = approved or origin.landing is not None
        with write_scope(f"agent-report:{origin.run_id}", automatic=not approved):
            # Re-reviewing an unchanged source entry can advance its SHA while approving the same issue draft.
            intent = _Intent.make("create-issue", repo, "/issues", draft if approved else body, repo)
            credential = api.auth

            async def prepare() -> str:
                current_origin = await resolve_origin() if resolve_origin is not None else origin
                creator = await api.get_model("/user", _IssueCreator, essential=True)
                return _AgentIssueWrite(origin=current_origin, creator_id=creator.id).model_dump_json()

            async def reconcile(previous: Row) -> tuple[IssuePayload, int | None] | None:
                if previous["failure"] == "rejected":
                    return None
                evidence: str = previous["evidence"]
                if evidence.startswith("matched:"):
                    match = await api.get_model(
                        f"{path}/{evidence.removeprefix('matched:')}", IssuePayload, essential=True
                    )
                    return match, None
                if previous["receipt"] is not None:
                    number = previous["receipt"]
                    issue = await api.get_model(f"{path}/{number}", IssuePayload, essential=True)
                    if (
                        issue.number != number
                        or issue.is_pull_request
                        or (require_exact_reply and not issue.matches_link(repo, number))
                    ):
                        raise ActionError("GitHub did not confirm the journaled issue receipt", 409)
                else:
                    recovered = await _find_agent_issue(api, intent, previous, essential=True)
                    if recovered.issue is None:
                        raise ActionError("The earlier agent report has no confirmed GitHub receipt", 409)
                    issue = recovered.issue
                return issue, issue.number

            async def duplicate() -> tuple[IssuePayload, str] | None:
                page = await api.get_pages(path, IssuePayload, {"state": "open"}, max_pages=None, essential=True)
                title = _issue_title_key(report.title)
                matches = (
                    issue
                    for issue in page.items
                    if issue.state == "open" and not issue.is_pull_request and _issue_title_key(issue.title) == title
                )
                match = min(matches, key=lambda issue: issue.number, default=None)
                return (match, f"matched:{match.number}") if match is not None else None

            async def confirm() -> None:
                await before_write()
                await self._authorize(intent, approved)
                if api.auth is not credential:
                    raise ActionError("The GitHub credential changed during issue submission", 409)

            async def dispatch(_evidence: str | None) -> tuple[IssuePayload, int]:
                outgoing = {**body, "body": f"{body['body']}\n\n{intent.marker}"}
                response = await api.post(path, outgoing)
                issue = validate_payload(path, IssuePayload, response)
                if require_exact_reply and (
                    not issue.matches_link(repo, issue.number)
                    or not isinstance(response, dict)
                    or response.get("body") != outgoing["body"]
                    or response.get("title") != outgoing["title"]
                ):
                    raise UnexpectedResponseError(
                        "GitHub did not confirm creation of the approved draft in its repository"
                    )
                return issue, issue.number

            return await self._execute(
                intent,
                approved,
                prepare,
                reconcile,
                dispatch,
                find_duplicate=None if approved else duplicate,
                before_dispatch=confirm,
            )

    async def _authorize(self, intent: _Intent, approved: bool) -> Approval:
        settings = self._runtime.services.get(AutomationService.id)
        policy = settings.policy_for_repo(intent.destination) if isinstance(settings, AutomationService) else None
        if approved and not automatic_invocation.get():
            return "explicit"
        if policy is not None and policy.allows_automatic(intent.action):
            return "policy"
        await self._audit(intent, "denied", "failed", failure="approval required")
        raise ActionError(f"{intent.action} needs approval for {intent.destination}", 403)

    async def _audit(
        self,
        intent: _Intent,
        approval: Approval,
        phase: Phase,
        *,
        evidence: str | None = None,
        receipt: int | None = None,
        failure: str | None = None,
    ) -> None:
        await self._runtime.db.execute(
            "INSERT INTO remote_write_audit "
            "(intent, fingerprint, action, destination, target, approval, phase, ts, evidence, receipt, failure) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                intent.key,
                intent.fingerprint,
                intent.action,
                intent.destination,
                intent.target,
                approval,
                phase,
                time.time(),
                evidence,
                receipt,
                failure,
            ),
        )

    async def _previous(self, intent: _Intent) -> Row | None:
        previous = await self._runtime.db.fetch_one(
            "SELECT fingerprint, approval, phase, evidence, receipt, failure, ts FROM remote_write_audit "
            "WHERE intent = ? AND approval != 'denied' ORDER BY id DESC LIMIT 1",
            (intent.key,),
        )
        if previous is not None and previous["fingerprint"] != intent.fingerprint:
            raise ActionError("this write intent was already used with a different target or payload", 409)
        return previous

    async def _execute[T](
        self,
        intent: _Intent,
        approved: bool,
        prepare: Callable[[], Awaitable[str | None]],
        reconcile: Callable[[Row], Awaitable[tuple[T, int | None] | None]],
        dispatch: Callable[[str | None], Awaitable[tuple[T, int | None]]],
        *,
        find_duplicate: Callable[[], Awaitable[tuple[T, str] | None]] | None = None,
        before_dispatch: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        async with self._lock(f"key:{intent.key}"), self._lock(f"repo:{intent.destination}"):
            approval = await self._authorize(intent, approved)
            previous = await self._previous(intent)
            if previous is not None:
                recovered = await reconcile(previous)
                if recovered is not None:
                    result, receipt = recovered
                    if previous["phase"] != "done":
                        await self._audit(intent, approval, "done", evidence=previous["evidence"], receipt=receipt)
                    return result
            if find_duplicate is not None:
                duplicate = await find_duplicate()
                if duplicate is not None:
                    result, duplicate_evidence = duplicate
                    await self._audit(intent, approval, "done", evidence=duplicate_evidence)
                    return result
            if (
                previous is None
                or previous["phase"] == "done"
                or (intent.action == "create-issue" and previous["failure"] == "rejected")
            ):
                evidence = await prepare()
            else:
                evidence = previous["evidence"]
            approval = await self._authorize(intent, approved)
            await self._audit(intent, approval, "started", evidence=evidence)
            dispatching = False
            try:
                if before_dispatch is not None:
                    await before_dispatch()
                dispatching = True
                result, receipt = await dispatch(evidence)
            except (Exception, asyncio.CancelledError) as error:
                failure = "rejected" if not dispatching or _request_rejected(error) else type(error).__name__
                await self._audit(intent, approval, "failed", evidence=evidence, failure=failure)
                raise
            await self._audit(intent, approval, "done", evidence=evidence, receipt=receipt)
            return result

    async def github[T](
        self,
        api: GitHubClient,
        repo: str,
        action: GitHubAction,
        body: dict[str, JsonValue],
        decode: Callable[[JsonValue], T],
        *,
        approved: bool,
        number: int | None = None,
        project_id: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        """Apply a GitHub action and recover its result from GitHub after an interrupted attempt."""
        verb, suffix, receipt_field = _GITHUB_ROUTES[action]
        path = f"/repos/{repo}{suffix.format(number=number)}"
        target = str(number) if number is not None else suffix
        if action == "open-pull-request":
            target = f"{body['head']} -> {body['base']}"
        intent = _Intent.make(action, repo.lower(), target, body, project_id or repo.lower())
        marker = intent.marker
        outgoing = {**body, "body": f"{body['body']}\n\n{marker}"} if receipt_field is not None else body

        async def prepare() -> str | None:
            if action != "rerun-failed-jobs":
                return None
            run = await api.get_model(path.removesuffix("/rerun-failed-jobs"), RunPayload, essential=True)
            return str(run.run_attempt)

        async def reconcile(previous: Row) -> tuple[T, int | None] | None:
            if receipt_field is not None:
                found = await _find_created(api, path, action, repo, body, marker, previous["receipt"])
            elif action == "rerun-failed-jobs":
                if previous["phase"] == "done" and request_intent.get() is not None:
                    return decode(None), None
                run = await api.get_model(path.removesuffix("/rerun-failed-jobs"), RunPayload, essential=True)
                if run.run_attempt <= int(previous["evidence"]):
                    if previous["failure"] == "rejected" and run.status == "completed":
                        return None
                    raise ActionError("GitHub has not settled the previous workflow re-run", 409)
                if previous["phase"] == "done" and run.status == "completed":
                    return None
                return decode(None), None
            else:
                found = await api.get_json(path, essential=True)
                if not _matches_update(action, body, found) and not (
                    previous["phase"] == "done" and request_intent.get() is not None
                ):
                    return None
            if found is None:
                return None
            return decode(found), _receipt(found, receipt_field)

        async def dispatch(_evidence: str | None) -> tuple[T, int | None]:
            if before_write is not None:
                await before_write()
            send = {"POST": api.post, "PATCH": api.patch, "PUT": api.put}[verb]
            response = await send(path, outgoing)
            result = decode(response)
            return result, _receipt(response, receipt_field)

        return await self._execute(intent, approved, prepare, reconcile, dispatch)

    async def push(
        self,
        checkout: Path,
        remote: str,
        branch: str,
        *,
        approved: bool,
        set_upstream: bool = False,
        force_with_lease: bool = False,
        commit: str | None = None,
        expected_sha: str | None = None,
        expected_repo: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> str | None:
        """Push one commit to the remote's authorized destinations, returning a safe failure summary."""
        await gitops.require_remote(checkout, remote)
        ref = f"refs/heads/{await gitops.require_local_branch(checkout, branch)}"
        sha = await gitops.verified_commit(checkout, commit or ref)
        if expected_sha is not None and sha != expected_sha:
            raise ActionError("The issue branch changed after checks passed", 409)
        env = tree.minimal_env(gitops.transport_env())
        urls = await gitops.run(checkout, "remote", "get-url", "--push", "--all", "--", remote, env=env, check=False)
        targets = dict.fromkeys(urls.stdout.splitlines())
        if not urls.ok or not targets or "" in targets:
            raise ActionError("this remote has no usable push URL", 409)
        if expected_repo is not None and any(
            (parse_github_slug(url) or "").lower() != expected_repo for url in targets
        ):
            raise ActionError(f"Push destination differs from issue repository {expected_repo}", 409)
        fetch = await gitops.run(checkout, "config", "--get-all", f"remote.{remote}.fetch", env=env, check=False)
        plan = _PushPlan(
            checkout,
            remote,
            ref,
            sha,
            f"refs/remotes/{remote}/{branch}" if force_with_lease else None,
            tuple(fetch.stdout.splitlines()),
            branch.startswith(gitops.DELEGATED_BRANCH_PREFIX),
        )
        destinations = [(url, plan.intent(url)) for url in targets]
        # Check the whole fan-out before dispatching to the first repository.
        key = request_intent.get()
        if len(destinations) > 1 or key is not None:
            for _, intent in destinations:
                await self._authorize(intent, approved)
        plan_key = _digest(["push", checkout.as_posix(), key]) if key is not None else None
        fingerprint = _digest([remote, ref, sha, force_with_lease, list(targets)])
        if plan_key is not None and await self._pin_push_plan(plan_key, fingerprint):
            return None
        try:
            for index, (url, intent) in enumerate(destinations, start=1):
                await self._push_to(
                    plan, url, intent, approved, update_tracking=index == len(destinations), before_write=before_write
                )
        except _PushFailed as failure:
            return str(failure)
        if set_upstream:
            await gitops.run(checkout, "config", "--replace-all", f"branch.{branch}.remote", remote)
            await gitops.run(checkout, "config", "--replace-all", f"branch.{branch}.merge", ref)
        if plan_key is not None:
            await self._runtime.db.execute("UPDATE remote_push_plans SET done = 1 WHERE intent = ?", (plan_key,))
        return None

    async def _pin_push_plan(self, key: str, fingerprint: str) -> bool:
        await self._runtime.db.execute(
            "INSERT INTO remote_push_plans (intent, fingerprint) VALUES (?, ?) ON CONFLICT (intent) DO NOTHING",
            (key, fingerprint),
        )
        plan = await self._runtime.db.fetch_one(
            "SELECT fingerprint, done FROM remote_push_plans WHERE intent = ?", (key,)
        )
        assert plan is not None
        if plan["fingerprint"] != fingerprint:
            raise ActionError("this write intent was already used with a different target or payload", 409)
        return bool(plan["done"])

    async def _push_to(
        self,
        plan: _PushPlan,
        url: str,
        intent: _Intent,
        approved: bool,
        *,
        update_tracking: bool,
        before_write: Callable[[], Awaitable[None]] | None,
    ) -> None:
        checkout, ref, sha = plan.checkout, plan.ref, plan.sha
        alias = f"forge-write-{uuid.uuid4().hex}"
        env = (
            await gitops.without_project_code(checkout, transport=True)
            if plan.untrusted
            else tree.minimal_env(gitops.transport_env())
        )
        env["FORGE_PUSH_URL"] = url
        if url.lower().startswith(("http://", "https://")):
            _transport_setting(env, f"http.{url}.followRedirects", "false")
        config = [
            f"--config-env=remote.{alias}.url=FORGE_PUSH_URL",
            f"--config-env=remote.{alias}.pushurl=FORGE_PUSH_URL",
            "-c",
            "http.followRedirects=false",
        ]
        # Transfer the original fetch mappings so a successful push updates the usual tracking refs.
        if update_tracking:
            for mapping in plan.fetch_mappings:
                config.extend(("-c", f"remote.{alias}.fetch={mapping}"))

        async def prepare() -> str | None:
            if plan.lease_ref is None:
                return None
            tracked = await gitops.run(
                checkout,
                "rev-parse",
                "--verify",
                "-q",
                "--end-of-options",
                plan.lease_ref,
                env=env,
                check=False,
            )
            return tracked.stdout.strip()

        async def reconcile(_previous: Row) -> tuple[bool, None] | None:
            await _check_pinned_url(checkout, config, env, alias, url)
            observed = await gitops.run(
                checkout, *config, "ls-remote", "--refs", "--", alias, ref, env=env, check=False
            )
            if not observed.ok:
                raise ActionError("cannot reconcile the previous push with the remote", 502)
            head, _, name = observed.stdout.strip().partition("\t")
            if name != ref:
                return None
            if head != sha:
                if not await gitops.ref_exists(checkout, f"{head}^{{commit}}"):
                    await fetch_remote(head, "--refmap=")
                if not await gitops.is_ancestor(checkout, sha, head):
                    return None
            if update_tracking and plan.fetch_mappings:
                await fetch_remote(ref)
            return True, None

        async def fetch_remote(wanted: str, *options: str) -> None:
            fetched = await gitops.run(
                checkout,
                *config,
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-auto-maintenance",
                "--no-recurse-submodules",
                *options,
                "--",
                alias,
                wanted,
                env=env,
                check=False,
            )
            if not fetched.ok:
                raise ActionError("cannot fetch the previous push's remote ref for reconciliation", 502)

        async def dispatch(evidence: str | None) -> tuple[bool, None]:
            await _check_pinned_url(checkout, config, env, alias, url)
            lease = [f"--force-with-lease={ref}:{evidence}"] if evidence is not None else []
            async with _pre_push_hook(plan, env) as hook_env:
                if before_write is not None:
                    await before_write()
                result = await gitops.run(
                    checkout,
                    *config,
                    "push",
                    "--no-mirror",
                    "--no-follow-tags",
                    "--recurse-submodules=no",
                    *lease,
                    "--",
                    alias,
                    f"{sha}:{ref}",
                    env=hook_env,
                    timeout_s=600,
                    check=False,
                )
            if not result.ok:
                raise _PushFailed("git push timed out" if result.timed_out else f"git push exited {result.exit_code}")
            return True, None

        await self._execute(intent, approved, prepare, reconcile, dispatch)


class _PushFailed(Exception):
    """Git failed to write the ref. Its raw output can contain remote credentials."""


def _request_rejected(error: BaseException) -> bool:
    return isinstance(error, GitHubError) and 400 <= error.status < 500 and error.status != 408


def _transport_setting(env: dict[str, str], key: str, value: str) -> None:
    index = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{index}"] = key
    env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(index + 1)


@asynccontextmanager
async def _pre_push_hook(plan: _PushPlan, env: dict[str, str]) -> AsyncIterator[dict[str, str]]:
    if plan.untrusted:
        yield env
        return
    hook_location = await gitops.run(
        plan.checkout, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push", env=env
    )
    hook_path = Path(hook_location.stdout.strip())
    if not hook_path.is_file() or not os.access(hook_path, os.X_OK):
        yield env
        return
    # Preserve the hook's configured remote and local ref when Git uses a pinned URL and object ID.
    with TemporaryDirectory(prefix="forge-pre-push-") as directory:
        hook = Path(directory) / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            'export GIT_CONFIG_COUNT="$FORGE_HOOK_CONFIG_COUNT"\n'
            "while read -r local_ref local_oid remote_ref remote_oid; do\n"
            '    printf "%s %s %s %s\\n" "$FORGE_HOOK_REF" "$local_oid" "$remote_ref" "$remote_oid"\n'
            'done | "$FORGE_PRE_PUSH_HOOK" "$FORGE_HOOK_REMOTE" "$2"\n',
            encoding="utf-8",
            newline="\n",
        )
        hook.chmod(0o755)
        hook_env = {
            **env,
            "FORGE_PRE_PUSH_HOOK": str(hook_path),
            "FORGE_HOOK_REMOTE": plan.remote,
            "FORGE_HOOK_REF": plan.ref,
            "FORGE_HOOK_CONFIG_COUNT": env.get("GIT_CONFIG_COUNT", "0"),
        }
        _transport_setting(hook_env, "core.hooksPath", directory)
        yield hook_env


async def _check_pinned_url(checkout: Path, config: list[str], env: dict[str, str], alias: str, url: str) -> None:
    remotes = await gitops.run(checkout, *config, "remote", "-v", env=env, check=False)
    lines = {line for line in remotes.stdout.splitlines() if line.startswith(f"{alias}\t")}
    if not remotes.ok or lines != {f"{alias}\t{url} (fetch)", f"{alias}\t{url} (push)"}:
        raise ActionError("git rewrote the pinned push destination", 409)


def _receipt(value: JsonValue, field: str | None) -> int | None:
    if field is None:
        return None
    number = value.get(field) if isinstance(value, dict) else None
    if type(number) is not int:
        raise UnexpectedResponseError("GitHub answered a write without its resource identifier")
    return number


def _issue_title_key(title: str) -> str:
    return " ".join(title.casefold().split())


def _recovery_window(row: Row) -> tuple[datetime, datetime]:
    started = datetime.fromtimestamp(row["ts"], UTC)
    # The audit is written before the repository/generation check and the POST.
    until = started + timedelta(seconds=2 * REQUEST_TIMEOUT_S) + _GITHUB_CLOCK_SKEW
    return started - _GITHUB_CLOCK_SKEW, until


async def _find_agent_issue(api: GitHubClient, intent: _Intent, row: Row, *, essential: bool) -> _IssueRecovery:
    write = _AgentIssueWrite.model_validate_json(row["evidence"])
    path = f"/repos/{intent.destination}/issues"
    since, until = _recovery_window(row)
    suffix = f"\n\n{intent.marker}"
    matches: dict[int, IssuePayload] = {}
    candidates: set[int] = set()
    for page in range(1, 11):
        issues = await api.get_json(
            path, {"state": "all", "since": since.isoformat(), "page": page, "per_page": 100}, essential=essential
        )
        if not isinstance(issues, list):
            raise UnexpectedResponseError("GitHub did not return a list for issue reconciliation")
        for item in issues:
            if not isinstance(item, dict) or item.get("pull_request") is not None:
                continue
            user = item.get("user")
            body = item.get("body")
            if not isinstance(user, dict) or user.get("id") != write.creator_id:
                continue
            issue = validate_payload(path, IssuePayload, item)
            if not since <= issue.created_at <= until:
                continue
            candidates.add(issue.number)
            if not isinstance(body, str) or not body.endswith(suffix):
                continue
            submitted_body = body.removesuffix(suffix)
            if (row["approval"] == "explicit" or write.origin.landing is not None) and not issue.matches_link(
                intent.destination, issue.number
            ):
                continue
            if row["approval"] == "explicit":
                provenance = _agent_provenance(write.origin)
                if not submitted_body.startswith(provenance):
                    continue
                submitted_body = submitted_body.removeprefix(provenance)
            submitted = {"title": item.get("title"), "body": submitted_body}
            if (
                _Intent.make("create-issue", intent.destination, intent.target, submitted).fingerprint
                != intent.fingerprint
            ):
                continue
            matches[issue.number] = issue
        if len(issues) < 100:
            return _IssueRecovery(next(iter(matches.values())) if len(matches) == 1 else None, candidates)
    return _IssueRecovery(None, candidates)


async def _find_created(
    api: GitHubClient,
    path: str,
    action: GitHubAction,
    repo: str,
    body: Mapping[str, JsonValue],
    marker: str,
    receipt: int | None,
) -> JsonValue:
    if receipt is not None:
        resource = f"/repos/{repo}/issues/comments" if action == "comment" else path
        return await api.get_json(f"{resource}/{receipt}", essential=True)

    params: dict[str, str | int | bool] = {}
    if action == "create-issue":
        params = {"state": "all", "sort": "created", "direction": "desc"}
    elif action == "open-pull-request":
        head = str(body["head"])
        qualified_head = head if ":" in head else f"{repo.split('/')[0]}:{head}"
        params = {"state": "all", "head": qualified_head, "base": str(body["base"])}
    for page in range(1, 11):
        items = await api.get_json(path, {**params, "page": page, "per_page": 100}, essential=True)
        if not isinstance(items, list):
            raise UnexpectedResponseError("GitHub did not return a list for write reconciliation")
        for item in items:
            if action == "create-issue" and isinstance(item, dict) and item.get("pull_request") is not None:
                continue
            text = item.get("body") if isinstance(item, dict) else None
            if isinstance(text, str) and text.rstrip().endswith(marker):
                return item
        if len(items) < 100:
            return None
    raise ActionError("could not finish looking for the previous GitHub write", 409)


def _matches_update(action: GitHubAction, body: Mapping[str, JsonValue], value: JsonValue) -> bool:
    if action == "set-labels":
        if not isinstance(value, list) or not isinstance(body["labels"], list):
            return False
        names = {str(item["name"]).casefold() for item in value if isinstance(item, dict) and "name" in item}
        return names == {str(label).casefold() for label in body["labels"]}
    return isinstance(value, dict) and all(value.get(key) == expected for key, expected in body.items())
