"""Work produced on a dashboard worktree branch, waiting for a one-click merge.

Bring-up to standards, adopt, delegate issue, and update dependencies all end
the same way: a branch in a worktree under the data dir, a diff, check
results, and the choice to merge (fast-forward the base branch only), keep the
branch, open a PR, or discard. This module stores those runs and lands them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import Path
from sqlite3 import Row
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr
from pydantic.json_schema import SkipJsonSchema

from forge_dashboard import gitops, landing, worktrees
from forge_dashboard.core.db import Database
from forge_dashboard.core.service import ActionError
from forge_dashboard.core.ui import ui
from forge_dashboard.domain.issue_lifecycle import IssueGeneration
from forge_dashboard.landing import REVIEW_GIT_ENV as REVIEW_GIT_ENV
from forge_dashboard.landing import IssueLandingApproval, IssueLandingReceipt, IssueLandingSource
from forge_dashboard.manifest.models import Check
from forge_dashboard.process.tree import minimal_env

BranchRunKind = Literal["standards", "adopt", "delegate", "update-deps"]
INTERRUPTED = "interrupted by a dashboard restart"
MAX_REVIEW_DIFF_CHARS = 100_000


def check_suite_digest(checks: Sequence[Check]) -> str:
    payload = json.dumps([check.model_dump(mode="json") for check in checks], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


class BranchRunState(StrEnum):
    RUNNING = "running"
    READY = "ready"
    MERGED = "merged"
    PR_OPENED = "pr-opened"
    DISCARDED = "discarded"
    FAILED = "failed"


BRANCH_STATE_UI = ui(
    format="badge",
    enum_labels={"ready": "ready to merge", "pr-opened": "PR opened"},
    tones={
        "running": "info",
        "ready": "warn",
        "merged": "good",
        "pr-opened": "good",
        "discarded": "neutral",
        "failed": "bad",
    },
)


class CheckOutcomeBrief(BaseModel):
    check_id: str
    label: str
    outcome: str = Field(
        json_schema_extra=ui(
            format="badge", tones={"passed": "good", "failed": "bad", "error": "bad", "timeout": "warn"}
        )
    )


class Score(BaseModel):
    """Compliance checks passing out of applicable."""

    passing: int
    total: int


class ReviewCommits(BaseModel):
    base_sha: str = Field(json_schema_extra=ui(format="code"))
    head_sha: str = Field(json_schema_extra=ui(format="code"))

    @classmethod
    def of(cls, run: BranchRun, tips: dict[str, str]) -> ReviewCommits | None:
        base = tips.get(f"refs/heads/{run.base_branch}")
        head = tips.get(f"refs/heads/{run.branch}")
        return cls(base_sha=base, head_sha=head) if base and head else None

    async def diff(self, repo: Path) -> str:
        """Read only the pinned trees. Git replacement refs and diff drivers cannot change the patch."""
        diff = await gitops.diff(
            repo,
            "--no-textconv",
            "--submodule=short",
            "--ignore-submodules=none",
            self.base_sha,
            self.head_sha,
            "--",
            env=minimal_env(REVIEW_GIT_ENV),
        )
        if len(diff) > MAX_REVIEW_DIFF_CHARS:
            raise ActionError("the branch diff is too large for an independent review", status=409)
        return diff


class BranchReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["approve", "request-changes"]
    findings: list[str]

    @classmethod
    def parse(cls, verdict: str) -> BranchReviewDecision:
        def unique_fields(entries: list[tuple[str, object]]) -> dict[str, object]:
            value = dict(entries)
            if len(value) != len(entries):
                raise ValueError("The review contains duplicate fields")
            return value

        return cls.model_validate(json.loads(verdict, object_pairs_hook=unique_fields))


class BranchReview(ReviewCommits):
    status: Literal["running", "completed", "stale", "failed"] = Field(
        json_schema_extra=ui(format="badge", tones={"running": "info", "stale": "warn", "failed": "bad"})
    )
    verdict: str | None = None
    error: str | None = None
    _landing_approval: IssueLandingApproval | None = PrivateAttr(None)

    @property
    def landing_approval(self) -> IssueLandingApproval | None:
        return self._landing_approval

    @landing_approval.setter
    def landing_approval(self, approval: IssueLandingApproval | None) -> None:
        self._landing_approval = approval

    def check_tips(self, commits: ReviewCommits | None) -> BranchReview:
        if self.status == "completed" and (
            commits is None or (self.base_sha, self.head_sha) != (commits.base_sha, commits.head_sha)
        ):
            return self.model_copy(update={"status": "stale"})
        return self


class BranchRun(BaseModel):
    id: int = Field(json_schema_extra=ui(hidden=True))
    project_id: str
    kind: BranchRunKind = Field(json_schema_extra=ui(format="badge"))
    title: str
    branch: str = Field(json_schema_extra=ui(format="code"))
    worktree: str = Field(json_schema_extra=ui(format="path"))
    base_branch: str = Field(json_schema_extra=ui(format="code"))
    base_sha: str = Field(json_schema_extra=ui(format="code", hidden=True))
    state: BranchRunState = Field(json_schema_extra=BRANCH_STATE_UI)
    created_at: float = Field(json_schema_extra=ui(format="relative-time"))
    updated_at: float = Field(json_schema_extra=ui(format="relative-time"))
    job_id: str | None = Field(None, json_schema_extra=ui(hidden=True))
    issue_generation: IssueGeneration | None = Field(None, json_schema_extra=ui(hidden=True))
    checked_sha: str | None = Field(None, json_schema_extra=ui(hidden=True))
    checked_suite: SkipJsonSchema[str | None] = Field(None, exclude=True)
    agent_run_ids: list[str] = Field(default_factory=list, json_schema_extra=ui(hidden=True))
    summary: str | None = None
    checks: list[CheckOutcomeBrief] = Field(default_factory=list, json_schema_extra=ui(columns=["label", "outcome"]))
    files_changed: int = 0
    diffstat: str = Field("", json_schema_extra=ui(format="code"))
    pr_url: str | None = Field(None, json_schema_extra=ui(format="url"))
    error: str | None = None
    agent_attempts: int = Field(0, json_schema_extra=ui(short_label="attempts"))
    compliance_before: Score | None = None
    compliance_after: Score | None = None
    still_failing: list[str] = Field(default_factory=list, json_schema_extra=ui(help="Compliance checks left failing."))
    deterministic_fixes: list[str] = Field(default_factory=list)
    hooks_installed: bool | None = None
    review: BranchReview | None = None

    @property
    def can_review(self) -> bool:
        return self.state in (BranchRunState.READY, BranchRunState.PR_OPENED) and bool(self.agent_run_ids)

    @classmethod
    def from_row(cls, row: Row) -> BranchRun:
        run = cls.model_validate_json(row["record"])
        if row["review"] is not None:
            data = json.loads(row["review"])
            run.review = BranchReview.model_validate(data)
            if (approval := data.get("landing_approval")) is not None:
                run.review.landing_approval = IssueLandingApproval.model_validate(approval)
        return run


async def unique_branch(repo: Path, wanted: str) -> str:
    """`wanted`, or `wanted-2`, `wanted-3`, ... when runs start within the same second."""
    candidate, suffix = wanted, 1
    while await gitops.ref_exists(repo, f"refs/heads/{candidate}"):
        suffix += 1
        candidate = f"{wanted}-{suffix}"
    return candidate


class BranchWork:
    """Persistence and landing for branch runs."""

    def __init__(self, db: Database, worktree_root: Path) -> None:
        self._db = db
        self._worktree_root = worktree_root

    async def start(
        self,
        *,
        repo: Path,
        project_id: str,
        kind: BranchRunKind,
        title: str,
        branch_prefix: str,
        base_branch: str,
        job_id: str,
        issue_generation: IssueGeneration | None = None,
    ) -> tuple[BranchRun, worktrees.Worktree]:
        """Create the worktree on a fresh branch from `base_branch` and record the run."""
        base_sha = (await gitops.output(repo, "rev-parse", f"refs/heads/{base_branch}")).strip()
        branch = await unique_branch(repo, f"{branch_prefix}/{worktrees.timestamp()}")
        path = worktrees.worktree_path(self._worktree_root, project_id, branch)
        git_env = await gitops.without_project_code(repo) if kind == "delegate" else None
        worktree = await worktrees.create(repo, path, base=base_sha, branch=branch, env=git_env)
        try:
            now = time.time()
            run = BranchRun(
                id=0,
                project_id=project_id,
                kind=kind,
                title=title,
                branch=branch,
                worktree=str(path),
                base_branch=base_branch,
                base_sha=base_sha,
                state=BranchRunState.RUNNING,
                created_at=now,
                updated_at=now,
                job_id=job_id,
                issue_generation=issue_generation,
            )
            run_id = await self._db.execute(
                "INSERT INTO branch_runs (project_id, kind, job_id, started_at, state, record) VALUES (?,?,?,?,?,?)",
                (project_id, kind, job_id, now, run.state, run.model_dump_json(exclude={"review"})),
            )
            run = await self.save(run.model_copy(update={"id": run_id}))
        except BaseException:
            await worktrees.remove(worktree, delete_branch=True, env=git_env)
            raise
        return run, worktree

    @asynccontextmanager
    async def guarded(
        self, run: BranchRun, repo: Path, *, on_change: Callable[[BranchRun], Awaitable[None]] | None = None
    ) -> AsyncIterator[None]:
        """Whatever ends the work on `run` early, the run is not left `running` with nothing able to stop it.

        A failure records the error and keeps the worktree and branch, so the
        work can be inspected and discarded. A cancellation discards the run:
        the user stopped it. A run the work already moved on (`finish`) stays as recorded.
        """
        try:
            yield
        except asyncio.CancelledError:
            await self._end_unfinished(run.id, repo, BranchRunState.DISCARDED, "cancelled", on_change, remove=True)
            raise
        except Exception as error:
            await self._end_unfinished(
                run.id, repo, BranchRunState.FAILED, worktrees.describe_failure(error), on_change, remove=False
            )
            raise

    async def _end_unfinished(
        self,
        run_id: int,
        repo: Path,
        state: BranchRunState,
        error: str,
        on_change: Callable[[BranchRun], Awaitable[None]] | None,
        *,
        remove: bool,
    ) -> None:
        current = await self.get(run_id)
        if current.state is not BranchRunState.RUNNING:
            return
        if remove:
            await self._remove(current, repo)
        ended = await self.save(current.model_copy(update={"state": state, "error": error}))
        if on_change is not None:
            await on_change(ended)

    async def fail_interrupted(self) -> None:
        """Runs still `running` at startup lost their job: fail them, keeping their worktrees to inspect or discard."""
        rows = await self._db.fetch_all("SELECT record FROM branch_runs WHERE state = ?", (BranchRunState.RUNNING,))
        for row in rows:
            run = BranchRun.model_validate_json(row["record"])
            await self.save(run.model_copy(update={"state": BranchRunState.FAILED, "error": INTERRUPTED}))
        await self._db.execute(
            "UPDATE branch_runs SET review = json_set(review, '$.status', 'failed', '$.error', ?) "
            "WHERE json_extract(review, '$.status') = 'running'",
            (INTERRUPTED,),
        )

    async def referenced_worktrees(self) -> list[Path]:
        """Worktree directories that runs still own: every run not yet merged or discarded."""
        rows = await self._db.fetch_all(
            "SELECT json_extract(record, '$.worktree') AS worktree FROM branch_runs WHERE state NOT IN (?, ?)",
            (BranchRunState.MERGED, BranchRunState.DISCARDED),
        )
        return [Path(row["worktree"]) for row in rows]

    async def save(self, run: BranchRun) -> BranchRun:
        stamped = run.model_copy(update={"updated_at": time.time()})
        record = stamped.model_dump(mode="json", exclude={"review"})
        record["checked_suite"] = stamped.checked_suite
        await self._db.execute(
            "UPDATE branch_runs SET state = ?, record = ? WHERE id = ?",
            (stamped.state, json.dumps(record), run.id),
        )
        return await self.get(run.id)

    async def save_review(self, run_id: int, review: BranchReview) -> None:
        """Update the review independently of landing, which writes the branch record."""
        record = review.model_dump(mode="json")
        if review.landing_approval is not None:
            record["landing_approval"] = review.landing_approval.model_dump(mode="json")
        await self._db.execute("UPDATE branch_runs SET review = ? WHERE id = ?", (json.dumps(record), run_id))

    @staticmethod
    async def review_tips(repo: Path) -> dict[str, str]:
        try:
            refs = await gitops.output(
                repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", env=minimal_env(REVIEW_GIT_ENV)
            )
        except gitops.GitError:
            return {}
        return dict(line.split(" ", 1) for line in refs.removesuffix("\n").split("\n") if line)

    async def get(self, run_id: int) -> BranchRun:
        row = await self._db.fetch_one("SELECT record, review FROM branch_runs WHERE id = ?", (run_id,))
        if row is None:
            raise ActionError(f"no branch run {run_id}", status=404)
        return BranchRun.from_row(row)

    async def recent(self, project_id: str | None = None, kind: str | None = None, limit: int = 50) -> list[BranchRun]:
        clauses: list[str] = []
        params: list[object] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._db.fetch_all(
            f"SELECT record, review FROM branch_runs {where} ORDER BY started_at DESC LIMIT ?", (*params, limit)
        )
        return [BranchRun.from_row(row) for row in rows]

    async def finish(
        self, run: BranchRun, repo: Path, *, summary: str, error: str | None = None, empty_error: str | None = None
    ) -> BranchRun:
        """Record the diff the run produced; a run with no changes or an error ends as failed.

        `empty_error` replaces the default message of a run that produced no changes.
        """
        revision = f"{run.base_sha}...{run.branch}"
        git_env = await gitops.without_project_code(repo) if run.kind == "delegate" else None
        diff_flags = ["--no-ext-diff", "--no-textconv"] if git_env is not None else []
        stat = await gitops.run(repo, "diff", *diff_flags, "--stat", revision, env=git_env)
        names = await gitops.run(repo, "diff", *diff_flags, "--name-only", "-z", revision, env=git_env)
        files = names.stdout.count("\0")
        state = BranchRunState.FAILED if error is not None or files == 0 else BranchRunState.READY
        if files == 0 and error is None:
            error = empty_error or "the run produced no changes"
        return await self.save(
            run.model_copy(
                update={
                    "state": state,
                    "summary": summary,
                    "error": error,
                    "files_changed": files,
                    "diffstat": stat.stdout.strip(),
                }
            )
        )

    async def diff(self, run: BranchRun, repo: Path) -> str:
        if run.kind == "delegate":
            return await gitops.diff(
                repo, "--no-textconv", f"{run.base_sha}...{run.branch}", env=await gitops.without_project_code(repo)
            )
        return await gitops.diff(repo, f"{run.base_sha}...{run.branch}")

    @staticmethod
    async def issue_landing_source(run: BranchRun, repo: Path, ref: IssueGeneration) -> IssueLandingSource:
        return IssueLandingSource(
            issue=ref,
            run_id=run.id,
            project_id=run.project_id,
            git_dir=await landing.git_dir(repo),
            branch=run.branch,
            target=run.base_branch,
        )

    async def finish_issue_landing(self, run: BranchRun, repo: Path, receipt: IssueLandingReceipt) -> BranchRun:
        """Clean up a confirmed run if its source still matches the receipt."""
        approval = receipt.approval
        source = approval.source
        path = Path(run.worktree)
        tip = await landing.ref_tip(repo, f"refs/heads/{source.target}")
        source_tip = await landing.ref_tip(repo, f"refs/heads/{source.branch}")
        preserved = "Landing confirmed. The worktree needs manual cleanup."
        if (
            source != await self.issue_landing_source(run, repo, source.issue)
            or self._worktree_root.resolve() not in path.resolve().parents
            or source_tip != approval.head_sha
            or tip is None
            or (tip != approval.head_sha and not await landing.is_fast_forward(repo, approval.head_sha, tip))
        ):
            return await self.save(run.model_copy(update={"error": preserved}))
        if path.exists():
            checkout = await landing.checkout_of(repo, source.branch)
            if checkout is None or checkout.resolve() != path.resolve():
                return await self.save(run.model_copy(update={"error": preserved}))
            env = await gitops.without_project_code(path)
            status = await gitops.output(path, "status", "--porcelain", "--ignored=matching", env=env)
            # Sparse or assume-unchanged index entries can hide edits from Git's cleanliness checks.
            indexed = await gitops.output(path, "ls-files", "-v", "-z", env=env)
            flags = [entry[0] for entry in indexed.split("\0") if entry]
            if status or any(flag == "S" or flag.islower() for flag in flags):
                return await self.save(run.model_copy(update={"error": preserved}))
            result = await gitops.run(
                repo, "worktree", "remove", "--", str(path), env=await gitops.without_project_code(repo), check=False
            )
            if not result.ok:
                return await self.save(run.model_copy(update={"error": preserved}))
        # Preserve the source ref after worktree removal. Other local worktrees may use it.
        return await self.save(run.model_copy(update={"state": BranchRunState.MERGED, "error": None}))

    async def merge(
        self, run: BranchRun, repo: Path, *, before_write: Callable[[], Awaitable[None]] | None = None
    ) -> BranchRun:
        """Fast-forward the base branch to the run's branch, then remove the worktree and branch.

        Raises:
            ActionError: when the base branch moved on (not a fast-forward), is checked
                out with local changes, or git refuses the update; the run stays ready.
        """
        run = await self.get(run.id)
        if run.state is not BranchRunState.READY:
            raise ActionError(f"run is {run.state.value}, not ready to merge", status=409)
        tip = (await gitops.output(repo, "rev-parse", f"refs/heads/{run.branch}")).strip()
        if run.checked_sha is not None and tip != run.checked_sha:
            raise ActionError("The issue branch changed after checks passed", 409)
        result = await landing.land(
            repo, run.base_branch, tip, untrusted=run.kind == "delegate", before_write=before_write
        )
        if result.outcome == "dirty":
            raise ActionError(
                f"{run.base_branch} is checked out with local changes at {result.checkout}; "
                "commit or stash them there, then merge again (the branch is kept)",
                status=409,
            )
        if result.outcome == "refused":
            raise ActionError(
                f"git refused to move {run.base_branch} to {run.branch}: {result.detail} (the branch is kept)",
                status=409,
            )
        if result.outcome != "updated":
            raise ActionError(
                f"{run.base_branch} cannot fast-forward to {run.branch} ({result.outcome}); merge it by hand or "
                "discard and rerun",
                status=409,
            )
        await self._remove(run, repo)
        return await self.save(run.model_copy(update={"state": BranchRunState.MERGED}))

    async def discard(self, run: BranchRun, repo: Path) -> BranchRun:
        """Remove the worktree and delete the branch."""
        run = await self.get(run.id)
        if run.state is BranchRunState.RUNNING:
            raise ActionError("the run is still running; cancel its job first", status=409)
        if run.state in (BranchRunState.MERGED, BranchRunState.DISCARDED):
            raise ActionError(f"run is already {run.state.value}", status=409)
        await self._remove(run, repo)
        return await self.save(run.model_copy(update={"state": BranchRunState.DISCARDED}))

    async def _remove(self, run: BranchRun, repo: Path) -> None:
        git_env = await gitops.without_project_code(repo) if run.kind == "delegate" else None
        await worktrees.remove(
            worktrees.Worktree(repo=repo, path=Path(run.worktree), branch=run.branch), delete_branch=True, env=git_env
        )
