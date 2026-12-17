"""One maintainer-authored issue through every stage of opt-in backlog automation, and the same script with it off.

The pipeline only takes up issues the repository's maintainer wrote: an outside author's issue stays UNTRUSTED
by design, so "an issue" here is always maintainer-authored. GitHub, the provider quota feed, and every model
are fakes; the dashboard, its write broker, its quota admission, git, and the Bubblewrap sandbox are real.

Only the system's own triggers move the issue: the GitHub poll (`GitHubService.refresh`, the body of the poll
loop), job completion, and the queued-issue dispatcher. The dispatcher is a timed background loop that this
fixture does not start, so the script calls its body, `AgentsService._schedule_issue`, directly. The automated
script never calls a maintainer action; the tests that withhold a permission call one afterwards to show that
the parked step was waiting for it.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

import httpx
import pytest
import respx
from conftest import MANIFEST, Git
from test_github_service import SLUG, issue_json, mock_repository
from test_post_merge_review import OWNER, PROJECT, PUBLIC, ModelFixture, TrackerFixture, opened

from forge_dashboard.branchwork import BranchRun, BranchRunState
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.core.service import ActionError, NoInput
from forge_dashboard.domain.admission import QuotaSnapshot
from forge_dashboard.domain.issue_lifecycle import CouncilProposal, IssueStage
from forge_dashboard.domain.providers import ProviderRoute
from forge_dashboard.github.auth import AuthSource, GitHubAuth
from forge_dashboard.github.models import IssueRef
from forge_dashboard.manifest.loader import load_manifest
from forge_dashboard.process import tree
from forge_dashboard.process.sandbox import Sandbox
from forge_dashboard.services.agents import AgentsService, BranchRunInput, BranchRunsInput, IssueGenerationInput
from forge_dashboard.services.automation import AutomationConfig, AutomationService, ModelDispatch, RepoAutomationPolicy
from forge_dashboard.services.github import GitHubService
from forge_dashboard.services.issue_lifecycle import TrackedIssue
from forge_dashboard.services.jobs import JobsService
from forge_dashboard.services.projects import ProjectsService

ISSUE = 7
FOLLOW_UP = 17
REPO = SLUG.lower()
FIX_FILE = "GREETING.md"
HARNESS = "/fake-claude"
APPROVE = '{"decision":"approve","findings":[]}'
# Test modules are untyped to mypy, so the annotation keeps the fake's return type checked.
FINDING: str = PUBLIC
CHECK = '\n[[checks]]\nid = "fixture"\nlabel = "Fixture check"\nargv = ["true"]\n'
TRIAGE = CouncilProposal(
    summary="Banner omits the greeting",
    disposition="triage",
    comment="The banner template never reads the greeting.",
    severity="low",
    effort="small",
)
FULL_AUTOMATION = RepoAutomationPolicy(
    repo=REPO,
    owner=OWNER,
    enabled=True,
    provider_route="claude",
    issue_batch_landing=True,
    automatic_actions=(
        "investigate-issue",
        "comment",
        "apply-issue-triage",
        "queue-issue",
        "dispatch-issue",
        "review-branch",
        "merge-branch",
        "review-post-merge",
        "create-issue",
    ),
)
STAGES = [
    IssueStage.UNTRUSTED,
    IssueStage.INVESTIGATING,
    IssueStage.PROPOSED,
    IssueStage.TRIAGED,
    IssueStage.QUEUED,
    IssueStage.IN_PROGRESS,
    IssueStage.DONE,
]
COUNCIL = ["council", "council", "composer"]
FIX = ["issue_fix", "issue_fix", "review", "post_merge_review"]
# The first issue's calls, then Council on the follow-up the post-merge review filed.
MODEL_CALLS = [*COUNCIL, *FIX, *COUNCIL]
# Five rounds reach the follow-up's Council proposal; the sixth shows nothing else moves.
POLL_ROUNDS = 6


@dataclass
class Models:
    """Every model the pipeline calls. Each answers only after the dispatch admitted by quota confirms."""

    calls: list[str] = field(default_factory=list)
    observations: int = 0
    feed: ModelFixture = field(default_factory=ModelFixture)

    async def quota(self, provider: ProviderRoute) -> QuotaSnapshot:
        self.observations += 1
        snapshot: QuotaSnapshot = await self.feed.quota(provider)
        return snapshot

    async def council(self, _sandbox: Sandbox, dispatch: ModelDispatch, *, model: str, prompt: str) -> str:
        await dispatch.confirm()
        if "Synthesize the independent findings" in prompt:
            self.calls.append("composer")
            return TRIAGE.model_dump_json()
        self.calls.append("council")
        return "The banner template never reads the greeting."

    async def fix(self, _sandbox: Sandbox, dispatch: ModelDispatch, *, model: str, prompt: str) -> str:
        await dispatch.confirm()
        self.calls.append("issue_fix")
        if '"output"' in prompt:
            return json.dumps({"done": "Added the greeting"})
        return json.dumps({"command": f"printf 'hello\\n' > {FIX_FILE}"})

    async def post_merge(self, _sandbox: Sandbox, dispatch: ModelDispatch, *, model: str, prompt: str) -> str:
        await dispatch.confirm()
        self.calls.append("post_merge_review")
        assert "> +hello" in prompt
        return FINDING


async def require_bubblewrap() -> None:
    try:
        await Sandbox.require()
    except ActionError as error:
        pytest.skip(error.message)


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch) -> Models:
    fixture = Models()
    stream = tree.stream

    async def github_auth() -> GitHubAuth:
        return GitHubAuth(AuthSource.ENVIRONMENT, "fixture-only")

    async def review(
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        on_line: Callable[[str], None],
        *,
        timeout_s: float,
        stdin: bytes | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> tree.CompletedRun:
        if argv[0] != HARNESS:
            return await stream(argv, cwd, env, on_line, timeout_s=timeout_s, stdin=stdin, pass_fds=pass_fds)
        assert stdin is not None and b"# Independent branch review" in stdin
        fixture.calls.append("review")
        on_line(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": APPROVE}))
        return tree.CompletedRun(tuple(argv), 0, "", "", False, 0)

    monkeypatch.setattr("forge_dashboard.services.github.resolve_auth", github_auth)
    monkeypatch.setattr("forge_dashboard.services.automation.provider_executable", lambda _provider: HARNESS)
    monkeypatch.setattr("forge_dashboard.services.automation.refresh_usage", fixture.quota)
    monkeypatch.setattr("forge_dashboard.services.issue_council.council_text", fixture.council)
    monkeypatch.setattr("forge_dashboard.process.council_model.council_text", fixture.post_merge)
    monkeypatch.setattr(tree, "stream", review)
    return fixture


@dataclass
class Tracker:
    """GitHub's issues (the maintainer's report first, then anything the dashboard files) and their comments."""

    issues: TrackerFixture = field(default_factory=TrackerFixture)
    comments: list[str] = field(default_factory=list)

    def listing(self, _request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=self.issues.created)

    def comment(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)["body"]
        self.comments.append(body)
        return httpx.Response(
            201,
            json={
                "id": 900 + len(self.comments),
                "body": body,
                "html_url": f"https://github.com/{SLUG}/issues/{ISSUE}#comment",
                "created_at": "2026-12-01T00:00:00Z",
            },
        )


@pytest.fixture
def tracker(respx_mock: respx.MockRouter) -> Tracker:
    fixture = Tracker()
    fixture.issues.created.append(
        issue_json(ISSUE, "Greeting missing from the banner", body="The banner shows no greeting.")
    )
    mock_repository(respx_mock, pulls=[], workflows=[], runs=[])
    # One live issue list, whichever spelling of the slug the caller uses.
    for slug in (SLUG, REPO):
        respx_mock.get(f"/repos/{slug}/issues").mock(side_effect=fixture.listing)
    respx_mock.post("/graphql").mock(side_effect=fixture.issues.graphql)
    respx_mock.get("/user").respond(200, json={"id": 123})
    respx_mock.post(f"/repos/{REPO}/issues").mock(side_effect=fixture.issues.post)
    respx_mock.post(f"/repos/{SLUG}/issues/{ISSUE}/comments").mock(side_effect=fixture.comment)
    return fixture


@pytest.fixture
def widget(make_project: Callable[..., Path], git: Git) -> Path:
    """The user's checkout: a managed project with one check, its target branch not checked out."""
    repo = make_project("Widget", manifest=MANIFEST + CHECK)
    git(repo, "remote", "add", "origin", f"https://github.com/{SLUG}.git")
    git(repo, "switch", "--detach")
    return repo


@dataclass
class Pipeline:
    runtime: Runtime
    github: GitHubService
    jobs: JobsService
    agents: AgentsService
    stages: list[IssueStage]

    async def settle(self) -> None:
        """Wait for every job, including those a finishing job submits."""
        while rows := await self.runtime.db.fetch_all("SELECT id FROM jobs WHERE ended_at IS NULL"):
            for row in rows:
                await self.jobs.wait(row["id"])

    async def run(self) -> None:
        """Alternate the GitHub poll and the queued-issue dispatcher, as their loops would, until nothing moves."""
        async with asyncio.timeout(60):
            for _ in range(POLL_ROUNDS):
                await self.github.refresh(PROJECT)
                await self.settle()
                await self.agents._schedule_issue()
                await self.settle()

    async def stage(self, number: int = ISSUE) -> IssueStage | None:
        tracked = await self.agents.issue_store.get(REPO, number)
        return tracked.lifecycle.stage if tracked is not None else None

    async def branch(self) -> BranchRun:
        [run] = (await self.agents.branch_runs(BranchRunsInput(project_id=PROJECT))).runs
        return run

    async def writes(self) -> list[tuple[str, str, str]]:
        rows = await self.runtime.db.fetch_all("SELECT action, phase, approval FROM remote_write_audit ORDER BY id")
        return [(row["action"], row["phase"], row["approval"]) for row in rows]

    async def job_kinds(self) -> list[tuple[str, str]]:
        rows = await self.runtime.db.fetch_all("SELECT kind, status FROM jobs ORDER BY created_at, rowid")
        return [(row["kind"], row["status"]) for row in rows]


@asynccontextmanager
async def pipeline(
    data_paths: DataPaths, repo: Path, models: Models, policy: RepoAutomationPolicy, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Pipeline]:
    async with opened(data_paths, repo) as (runtime, github, jobs):
        # `opened` registers an unmanifested record; landing needs the manifest's checks, and the dispatcher
        # waits until the registry reports it has loaded.
        projects = cast(ProjectsService, runtime.services["projects"])
        agents = cast(AgentsService, runtime.services["agents"])
        automation = cast(AutomationService, runtime.services["automation"])
        record = replace(
            projects.record(PROJECT),
            role="managed",
            manifest=load_manifest(repo).manifest,
            has_manifest_file=True,
        )
        projects._records[PROJECT] = record
        projects.update_state(loaded=True)
        await github.project_upserted(record)
        agents.connect_issue_completion(models.fix)
        await automation.update_config(AutomationConfig(repositories=(policy,)))

        # Every lifecycle transition passes through the store, including those made inside jobs.
        stages: list[IssueStage] = []
        store = agents.issue_store
        save = store.save

        async def record_stage(tracked: TrackedIssue) -> TrackedIssue:
            stage = tracked.lifecycle.stage
            if tracked.lifecycle.ref.number == ISSUE and stages[-1:] != [stage]:
                stages.append(stage)
            return await save(tracked)

        monkeypatch.setattr(store, "save", record_stage)
        yield Pipeline(runtime, github, jobs, agents, stages)


def untouched(repo: Path, git: Git, head: str, *, issue_branch: str | None = None) -> None:
    """The checkout's tree, HEAD, and refs are as the user left them, apart from the fix's source branch."""
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "symbolic-ref", "-q", "HEAD", check=False) == ""
    assert not (repo / FIX_FILE).exists()
    refs = set(git(repo, "for-each-ref", "--format=%(refname)").splitlines())
    expected = {"refs/heads/main"} | ({f"refs/heads/{issue_branch}"} if issue_branch is not None else set())
    assert refs == expected
    assert issue_branch is None or issue_branch.startswith(f"forge-issue/{ISSUE}")


async def test_full_automation_takes_a_maintainer_issue_from_intake_to_a_landed_fix(
    data_paths: DataPaths,
    widget: Path,
    git: Git,
    models: Models,
    tracker: Tracker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await require_bubblewrap()
    base = git(widget, "rev-parse", "main")
    async with pipeline(data_paths, widget, models, FULL_AUTOMATION, monkeypatch) as flow:
        await flow.run()

        assert flow.stages == STAGES
        run = await flow.branch()
        assert run.state is BranchRunState.MERGED and run.checked_sha is not None
        assert git(widget, "rev-parse", "main") == run.checked_sha
        assert git(widget, "rev-list", "--parents", "-n", "1", "main").split() == [run.checked_sha, base]
        assert git(widget, "show", f"main:{FIX_FILE}") == "hello"
        receipt = await flow.runtime.writes.issue_landing_receipt(run.id)
        assert receipt is not None and receipt.owner == OWNER
        assert (receipt.approval.base_sha, receipt.approval.head_sha) == (base, run.checked_sha)
        assert receipt.approval.reviewer_run_id not in run.agent_run_ids

        assert await flow.writes() == [
            (action, phase, "policy")
            for action in ("comment", "merge-branch", "create-issue")
            for phase in ("started", "done")
        ]
        assert await flow.job_kinds() == [
            ("agents.investigate-issue", "succeeded"),
            ("agents.delegate", "succeeded"),
            ("agents.review-branch", "succeeded"),
            ("agents.review-post-merge", "succeeded"),
            ("agents.publish-post-merge-finding", "succeeded"),
            ("agents.investigate-issue", "attention"),
        ]

        assert models.calls == MODEL_CALLS
        automation = cast(AutomationService, flow.runtime.services["automation"])
        ledger = await automation.quota_ledger("claude")
        assert set(ledger.estimates) == set(MODEL_CALLS)
        assert all(account.projects.get(REPO, 0) > 0 for account in ledger.windows.values())

        [comment] = tracker.comments
        assert TRIAGE.comment is not None and TRIAGE.comment in comment
        follow_up = tracker.issues.created[-1]
        assert follow_up["number"] == FOLLOW_UP and follow_up["title"] == "Missing fallback"
        # The dashboard filed the follow-up, so Council's proposal for it waits for the maintainer.
        assert await flow.stage(FOLLOW_UP) is IssueStage.PROPOSED
    untouched(widget, git, base, issue_branch=run.branch)


async def test_without_council_an_owner_issue_is_queued_and_landed_uninvestigated(
    data_paths: DataPaths,
    widget: Path,
    git: Git,
    models: Models,
    tracker: Tracker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Council is optional: with Investigate issues off, an owner-authored issue is queued directly."""
    await require_bubblewrap()
    actions = tuple(action for action in FULL_AUTOMATION.automatic_actions if action != "investigate-issue")
    policy = FULL_AUTOMATION.model_copy(update={"automatic_actions": actions})
    base = git(widget, "rev-parse", "main")
    async with pipeline(data_paths, widget, models, policy, monkeypatch) as flow:
        await flow.run()

        assert flow.stages == STAGES
        run = await flow.branch()
        assert run.state is BranchRunState.MERGED and git(widget, "rev-parse", "main") == run.checked_sha
        assert models.calls == FIX
        assert not tracker.comments
        assert await flow.writes() == [
            (action, phase, "policy") for action in ("merge-branch", "create-issue") for phase in ("started", "done")
        ]
        assert await flow.stage(FOLLOW_UP) is IssueStage.UNTRUSTED
    untouched(widget, git, base, issue_branch=run.branch)


async def approve_proposal(flow: Pipeline) -> None:
    tracked = await flow.agents.issue_store.get(REPO, ISSUE)
    assert tracked is not None
    await flow.agents.approve_issue_proposal(
        IssueGenerationInput(project_id=PROJECT, issue_generation=tracked.lifecycle.ref)
    )
    assert await flow.writes() == [("comment", "started", "explicit"), ("comment", "done", "explicit")]


async def delegate_next(flow: Pipeline) -> None:
    await flow.agents.delegate_next_issue(NoInput())
    await flow.settle()


async def merge(flow: Pipeline) -> None:
    await flow.agents.merge_branch(BranchRunInput(run_id=(await flow.branch()).id))


MaintainerStep = Callable[[Pipeline], Awaitable[None]]
# The one maintainer action each of these parked steps waits for, and the stage it moves the issue to.
MAINTAINER_STEPS: dict[str, tuple[MaintainerStep, IssueStage]] = {
    "apply-issue-triage": (approve_proposal, IssueStage.TRIAGED),
    "dispatch-issue": (delegate_next, IssueStage.IN_PROGRESS),
    "issue_batch_landing": (merge, IssueStage.DONE),
}


@pytest.mark.parametrize(
    ("withheld", "parked_at", "model_calls", "written", "keeps_branch"),
    [
        ("enabled", None, 0, (), False),
        ("comment", IssueStage.PROPOSED, 3, (), False),
        ("apply-issue-triage", IssueStage.PROPOSED, 3, (), False),
        ("queue-issue", IssueStage.TRIAGED, 3, ("comment",), False),
        ("dispatch-issue", IssueStage.QUEUED, 3, ("comment",), False),
        ("review-branch", IssueStage.IN_PROGRESS, 5, ("comment",), True),
        ("issue_batch_landing", IssueStage.IN_PROGRESS, 6, ("comment",), True),
        ("merge-branch", IssueStage.IN_PROGRESS, 6, ("comment",), True),
        ("review-post-merge", IssueStage.DONE, 6, ("comment", "merge-branch"), True),
        ("create-issue", IssueStage.DONE, 7, ("comment", "merge-branch"), True),
    ],
)
async def test_without_full_automation_each_later_step_waits_for_the_maintainer(
    data_paths: DataPaths,
    widget: Path,
    git: Git,
    models: Models,
    tracker: Tracker,
    monkeypatch: pytest.MonkeyPatch,
    withheld: str,
    parked_at: IssueStage | None,
    model_calls: int,
    written: tuple[str, ...],
    keeps_branch: bool,
) -> None:
    if withheld in ("enabled", "issue_batch_landing"):
        policy = FULL_AUTOMATION.model_copy(update={withheld: False})
    else:
        actions = tuple(action for action in FULL_AUTOMATION.automatic_actions if action != withheld)
        policy = FULL_AUTOMATION.model_copy(update={"automatic_actions": actions})
    if withheld != "enabled":
        await require_bubblewrap()
    base = git(widget, "rev-parse", "main")
    async with pipeline(data_paths, widget, models, policy, monkeypatch) as flow:
        await flow.run()

        assert flow.stages == STAGES[: STAGES.index(parked_at) + 1 if parked_at is not None else 0]
        assert await flow.stage() is parked_at
        assert models.calls == MODEL_CALLS[:model_calls]
        assert await flow.writes() == [(action, phase, "policy") for action in written for phase in ("started", "done")]
        assert (git(widget, "rev-parse", "main") == base) is ("merge-branch" not in written)
        assert len(tracker.issues.created) == 1
        branch = (await flow.branch()).branch if keeps_branch else None
        if parked_at is IssueStage.IN_PROGRESS:
            # The fixed branch waits for a maintainer review or merge, so its job still asks for attention.
            assert [status for kind, status in await flow.job_kinds() if kind == "agents.delegate"] == ["attention"]
        if withheld == "enabled":
            assert models.observations == 0
            assert await flow.job_kinds() == []
            waiting = await flow.agents.issue_lifecycle(IssueRef(project_id=PROJECT, number=ISSUE))
            assert waiting.lifecycle is not None and waiting.lifecycle.stage is IssueStage.UNTRUSTED
        if withheld in MAINTAINER_STEPS:
            step, next_stage = MAINTAINER_STEPS[withheld]
            await step(flow)
            assert await flow.stage() is next_stage
            if next_stage is IssueStage.IN_PROGRESS:
                branch = (await flow.branch()).branch
            if next_stage is IssueStage.DONE:
                assert git(widget, "show", f"main:{FIX_FILE}") == "hello"
                branch = None  # the maintainer's merge removes the source branch
    untouched(widget, git, base, issue_branch=branch)
