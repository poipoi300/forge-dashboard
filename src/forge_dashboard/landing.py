"""Landing work from a dashboard worktree onto a user branch, only ever by fast-forward.

The target branch is updated with a compare-and-swap ref update when no
worktree has it checked out. When it is checked out in a clean worktree, the
update runs there as `git merge --ff-only`, so the checkout follows. When that
checkout has local changes, nothing is touched: the caller parks the work as
ready to apply.

Rebased fork syncs replace history by design (`rewrite=True`). A rewrite never
lands into a checked-out branch, clean or not: moving it would reset the
user's working tree, so it waits until the branch is checked out nowhere.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from forge_dashboard import gitops
from forge_dashboard.core.service import ActionError
from forge_dashboard.domain.issue_lifecycle import IssueGeneration
from forge_dashboard.process.tree import minimal_env

REVIEW_GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}

LandingOutcome = Literal["updated", "dirty", "checked-out", "refused", "not-fast-forward", "missing-branch"]


@dataclass(frozen=True)
class Landing:
    outcome: LandingOutcome
    checkout: Path | None
    previous_sha: str | None
    detail: str | None = None
    """Git's own message when it refused the update (outcome `refused`)."""


class IssueLandingSource(BaseModel, frozen=True):
    issue: IssueGeneration
    run_id: int
    project_id: str
    git_dir: str
    branch: str
    target: str


class IssueLandingApproval(BaseModel, frozen=True):
    source: IssueLandingSource
    base_sha: str
    head_sha: str
    reviewer_run_id: str


class IssueLandingReceipt(BaseModel, frozen=True):
    """The verified ref transition and the exact evidence used to authorize it."""

    id: str
    approval: IssueLandingApproval
    owner: str
    checks_digest: str

    @property
    def marker(self) -> str:
        return f"forge-dashboard issue landing {self.id}"


async def git_dir(repo: Path) -> str:
    path = await gitops.output(repo, "rev-parse", "--path-format=absolute", "--git-common-dir", env=minimal_env())
    return str(Path(path.strip()).resolve())


async def ref_tip(repo: Path, ref: str) -> str | None:
    """Read a direct local ref without following a symbolic branch alias."""
    result = await gitops.run(
        repo, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref, env=minimal_env(REVIEW_GIT_ENV)
    )
    for line in result.stdout.splitlines():
        name, sha, symbolic = line.split(" ", 2)
        if name == ref and not symbolic:
            return sha
    return None


async def is_fast_forward(repo: Path, base: str, head: str) -> bool:
    return (
        base != head
        and (
            await gitops.run(
                repo, "merge-base", "--is-ancestor", base, head, env=minimal_env(REVIEW_GIT_ENV), check=False
            )
        ).ok
    )


def reservation_path(root: Path, receipt: IssueLandingReceipt) -> Path:
    return root.resolve() / f"issue-landing-{receipt.id}"


async def release_reservation(repo: Path, path: Path) -> None:
    if path.exists():
        # The reservation has no checkout contents. Leave any path with user files alone.
        if path.is_symlink() or any(entry.name != ".git" for entry in path.iterdir()):
            return
        await gitops.run(
            repo,
            "worktree",
            "remove",
            "--force",
            "--",
            str(path),
            env=await gitops.without_project_code(repo),
            check=False,
        )


class IssueRefRejected(ActionError):
    """Preflight proved that the update was never attempted."""


async def advance_issue_ref(
    repo: Path, root: Path, receipt: IssueLandingReceipt, before_write: Callable[[], Awaitable[None]]
) -> None:
    """Reserve the target in an empty dashboard worktree and update the two verified refs."""
    approval = receipt.approval
    source = approval.source
    ref, target = f"refs/heads/{source.branch}", f"refs/heads/{source.target}"
    if (
        await ref_tip(repo, target) != approval.base_sha
        or await ref_tip(repo, ref) != approval.head_sha
        or not await is_fast_forward(repo, approval.base_sha, approval.head_sha)
    ):
        raise IssueRefRejected("The checked branch cannot fast-forward the reviewed target", 409)
    path = reservation_path(root, receipt)
    env = {**await gitops.without_project_code(repo), **REVIEW_GIT_ENV}
    reserved = await gitops.run(
        repo, "worktree", "add", "--no-checkout", "--", str(path), source.target, env=env, check=False
    )
    if not reserved.ok:
        await release_reservation(repo, path)
        raise IssueRefRejected("The target is checked out or unavailable for automated landing", 409)
    try:
        # Git prevents ordinary concurrent checkout of the branch while our reservation owns it.
        owners = [
            Path(w.path).resolve() for w in await gitops.worktrees(repo) if w.branch == source.target and not w.bare
        ]
        if owners != [path]:
            raise IssueRefRejected("The target checkout changed during landing", 409)
        if await ref_tip(repo, target) != approval.base_sha or await ref_tip(repo, ref) != approval.head_sha:
            raise IssueRefRejected("The target checkout changed during landing", 409)
        await before_write()
        transaction = (
            f"start\noption no-deref\nverify {ref} {approval.head_sha}\n"
            f"option no-deref\nupdate {target} {approval.head_sha} {approval.base_sha}\n"
            "prepare\ncommit\n"
        )
        result = await gitops.run(
            path,
            "update-ref",
            "--create-reflog",
            "-m",
            receipt.marker,
            "--stdin",
            stdin=transaction.encode(),
            env=env,
            check=False,
        )
        if not result.ok:
            if result.exit_code == 128 and not result.timed_out and result.stdout.splitlines() == ["start: ok"]:
                raise IssueRefRejected("The verified refs could not be locked for landing", 409)
            raise ActionError("Git did not confirm the issue ref update", 409)
    except IssueRefRejected:
        await release_reservation(repo, path)
        raise


async def confirms_issue_landing(repo: Path, receipt: IssueLandingReceipt) -> bool:
    """Confirm a marked update only while its reflog entry and live target agree."""
    approval = receipt.approval
    ref = f"refs/heads/{approval.source.target}"
    if await ref_tip(repo, ref) != approval.head_sha:
        return False
    log = await gitops.run(
        repo, "reflog", "show", "-1", "--format=%H %gs", ref, "--", env=minimal_env(REVIEW_GIT_ENV), check=False
    )
    return (
        log.ok
        and log.stdout.rstrip("\n") == f"{approval.head_sha} {receipt.marker}"
        and await ref_tip(repo, ref) == approval.head_sha
    )


async def checkout_of(repo: Path, branch: str) -> Path | None:
    """The worktree that has `branch` checked out, if any."""
    for worktree in await gitops.worktrees(repo):
        if worktree.branch == branch and not worktree.bare:
            return Path(worktree.path)
    return None


async def land(
    repo: Path,
    branch: str,
    new_sha: str,
    *,
    rewrite: bool = False,
    untrusted: bool = False,
    before_write: Callable[[], Awaitable[None]] | None = None,
) -> Landing:
    """Move `branch` to `new_sha` without ever touching a dirty checkout or resetting a clean one."""
    old = (await gitops.run(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)).stdout.strip()
    if not old:
        return Landing("missing-branch", None, None)
    if not rewrite and not await gitops.is_ancestor(repo, old, new_sha):
        return Landing("not-fast-forward", None, old)
    if before_write is not None:
        await before_write()
    checkout = await checkout_of(repo, branch)
    env = await gitops.without_project_code(checkout or repo) if untrusted else None
    if checkout is None:
        updated = await gitops.run(repo, "update-ref", f"refs/heads/{branch}", new_sha, old, env=env, check=False)
        if not updated.ok:
            return Landing("refused", None, old, gitops.failure_reason(updated))
        return Landing("updated", None, old)
    if rewrite:
        return Landing("checked-out", checkout, old)
    status = await gitops.status(checkout, env=env)
    # Untracked files do not make a checkout dirty here: git itself refuses a
    # fast-forward that would overwrite one, and that refusal parks the work.
    if any(entry.kind != "untracked" for entry in status.entries):
        return Landing("dirty", checkout, old)
    if status.branch.head != branch or status.branch.oid != old:
        return Landing("refused", checkout, old, "the target checkout changed during landing")
    merged = await gitops.run(checkout, "merge", "--ff-only", new_sha, env=env, check=False)
    if not merged.ok:
        return Landing("refused", checkout, old, gitops.failure_reason(merged))
    return Landing("updated", checkout, old)
