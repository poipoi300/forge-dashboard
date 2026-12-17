"""Post-merge findings use the confirmed landing and the existing issue broker."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from conftest import Git
from test_github_service import SLUG, issue_json, mock_repository

from forge_dashboard import landing
from forge_dashboard.container import build_runtime
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.domain.admission import SOURCES, QuotaPolicy, QuotaSnapshot, QuotaWindow
from forge_dashboard.domain.agent_issue import MAX_AGENT_ISSUE_DEPTH, AgentIssueReport
from forge_dashboard.domain.issue_lifecycle import IssueGeneration, IssueStage
from forge_dashboard.domain.providers import ProviderRoute
from forge_dashboard.domain.vouch import VouchSubject
from forge_dashboard.github.auth import AuthSource, GitHubAuth
from forge_dashboard.process.sandbox import Sandbox
from forge_dashboard.services.agents import AgentsService
from forge_dashboard.services.automation import (
    AutomationAction,
    AutomationConfig,
    AutomationService,
    ModelDispatch,
    RepoAutomationPolicy,
)
from forge_dashboard.services.github import GitHubService
from forge_dashboard.services.jobs import JobsService, JobStatus
from forge_dashboard.services.post_merge_reviews import MAX_POST_MERGE_ATTEMPTS
from forge_dashboard.services.projects import ProjectRecord, ProjectsService
from forge_dashboard.services.scheduler import SchedulerService
from forge_dashboard.write_broker import Approval, Phase, _Intent

OWNER = "monalisa"
PROJECT = "widget"
REVIEW = "agents.review-post-merge"
PUBLICATION = "agents.publish-post-merge-finding"
ISSUE_PATH = f"/repos/{SLUG.lower()}/issues"
PUBLIC = (
    '```forge-issue\n{"visibility":"public","title":"Missing fallback","body":"The committed branch omits it."}\n```'
)


@dataclass
class ModelFixture:
    calls: int = 0
    output: str = "No actionable regression."
    allow_usage: bool = True
    used_percent: float = 2
    denied: asyncio.Event = field(default_factory=asyncio.Event)
    prompts: list[str] = field(default_factory=list)
    before_confirm: asyncio.Event = field(default_factory=asyncio.Event)
    allow_confirm: asyncio.Event | None = None

    async def quota(self, provider: ProviderRoute) -> QuotaSnapshot:
        now = time.time()
        if not self.allow_usage:
            self.denied.set()
        return QuotaSnapshot(
            source=SOURCES[provider],
            observed_at=now,
            ordinary_usage_allowed=self.allow_usage,
            windows=(
                QuotaWindow(label="5h", used_percent=self.used_percent, resets_at=now + 1800, window_seconds=18000),
                QuotaWindow(label="7d", used_percent=2, resets_at=now + 1800, window_seconds=604800),
            ),
        )

    async def review(self, sandbox: Sandbox, dispatch: ModelDispatch, *, model: str, prompt: str) -> str:
        assert sandbox.executable == "fake-bwrap"
        assert dispatch.provider == "claude"
        assert model == "sonnet"
        assert "> +committed change" in prompt
        assert "Uncommitted change" not in prompt
        self.before_confirm.set()
        if self.allow_confirm is not None:
            await self.allow_confirm.wait()
        await dispatch.confirm()
        self.calls += 1
        self.prompts.append(prompt)
        return self.output


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> ModelFixture:
    fixture = ModelFixture()

    async def sandbox() -> Sandbox:
        return Sandbox("fake-bwrap")

    async def github_auth() -> GitHubAuth:
        return GitHubAuth(AuthSource.ENVIRONMENT, "fixture-only")

    monkeypatch.setattr(Sandbox, "require", staticmethod(sandbox))
    monkeypatch.setattr("forge_dashboard.services.github.resolve_auth", github_auth)
    monkeypatch.setattr("forge_dashboard.services.automation.provider_executable", lambda provider: "/fake-claude")
    monkeypatch.setattr("forge_dashboard.services.automation.refresh_usage", fixture.quota)
    monkeypatch.setattr("forge_dashboard.process.council_model.council_text", fixture.review)
    return fixture


@dataclass
class TrackerFixture:
    created: list[dict[str, object]] = field(default_factory=list)
    parent_reads: int = 0
    parent_available: bool = True
    next_number: int = 17

    def post(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer fixture-only"
        draft = json.loads(request.content)
        created = issue_json(self.next_number, draft["title"], body=draft["body"])
        created["created_at"] = datetime.now(UTC).isoformat()
        self.created.append(created)
        self.next_number += 1
        return httpx.Response(201, json=created)

    def graphql(self, request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content)["variables"]
        if "number" not in variables:
            return httpx.Response(200, json={"data": {"repository": {"pullRequests": {"totalCount": 0, "nodes": []}}}})
        number = variables["number"]
        created = next((issue for issue in self.created if issue["number"] == number), None)
        if number == 7:
            self.parent_reads += 1
        node = None
        if created is not None or (number == 7 and self.parent_available):
            issue = created if created is not None else issue_json(7, "Landed parent", state="closed")
            node = {
                "id": f"issue-{number}",
                "number": number,
                "state": str(issue["state"]).upper(),
                "title": issue["title"],
                "body": issue["body"],
                "url": issue["html_url"],
                "createdAt": issue["created_at"],
                "updatedAt": issue["updated_at"],
                "author": {"__typename": "User", "login": OWNER, "databaseId": 123},
                "labels": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                "timelineItems": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
                "userContentEdits": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
            }
        return httpx.Response(200, json={"data": {"repository": {"nameWithOwner": SLUG, "subject": node}}})


@pytest.fixture
def tracker(respx_mock: respx.MockRouter) -> TrackerFixture:
    fixture = TrackerFixture()
    mock_repository(respx_mock, issues=[], pulls=[], workflows=[], runs=[])
    respx_mock.post("/graphql").mock(side_effect=fixture.graphql)
    respx_mock.get("/user").respond(200, json={"id": 123})
    respx_mock.get(ISSUE_PATH).mock(side_effect=lambda _: httpx.Response(200, json=fixture.created))
    respx_mock.post(ISSUE_PATH).mock(side_effect=fixture.post)
    return fixture


@pytest.fixture
def checkout(tmp_path: Path, git: Git) -> Path:
    repo = tmp_path / PROJECT
    git.init(repo)
    git(repo, "remote", "add", "origin", f"https://github.com/{SLUG}.git")
    git(repo, "commit", "--allow-empty", "-m", "Base")
    git(repo, "switch", "-c", "landed")
    (repo / "sample.txt").write_text("committed change\n")
    git.commit_all(repo, "Complete fixture issue")
    return repo


@asynccontextmanager
async def opened(paths: DataPaths, repo: Path) -> AsyncIterator[tuple[Runtime, GitHubService, JobsService]]:
    runtime = build_runtime(paths)
    github = runtime.services["github"]
    jobs = runtime.services["jobs"]
    automation = runtime.services["automation"]
    projects = runtime.services["projects"]
    assert isinstance(github, GitHubService)
    assert isinstance(jobs, JobsService)
    assert isinstance(automation, AutomationService)
    assert isinstance(projects, ProjectsService)
    record = ProjectRecord(
        id=PROJECT,
        path=repo,
        role="unmanifested",
        manifest=None,
        manifest_issues=(),
        is_git=True,
        has_manifest_file=False,
    )
    projects._records[PROJECT] = record
    await runtime.open()
    try:
        await jobs.start()
        await automation.load_config()
        await automation.start()
        await github.project_upserted(record)
        yield runtime, github, jobs
    finally:
        await runtime.stop()


async def confirm_landing(
    runtime: Runtime, repo: Path, git: Git, *, parent: int = 7, opt_in: bool = True, allow_create: bool = True
) -> landing.IssueLandingReceipt:
    automation = runtime.services["automation"]
    assert isinstance(automation, AutomationService)
    policy = RepoAutomationPolicy(
        repo=SLUG,
        owner=OWNER,
        provider_route="claude",
        enabled=True,
        automatic_actions=(
            "merge-branch",
            "queue-issue",
            *(("create-issue",) if allow_create else ()),
            *(("review-post-merge",) if opt_in else ()),
        ),
        issue_batch_landing=True,
    )
    await automation.update_config(AutomationConfig(repositories=(policy,)))
    source = landing.IssueLandingSource(
        issue=IssueGeneration(repo=SLUG.lower(), number=parent, generation=3),
        run_id=42,
        project_id=PROJECT,
        git_dir=await landing.git_dir(repo),
        branch="landed",
        target="main",
    )
    receipt = await runtime.writes.land_issue_branch(
        repo,
        landing.IssueLandingApproval(
            source=source,
            base_sha=git(repo, "rev-parse", "main"),
            head_sha=git(repo, "rev-parse", "landed"),
            reviewer_run_id="earlier-branch-review",
        ),
        owner=OWNER,
        checks_digest="fixture-checks",
        before_write=AsyncMock(),
        can_dispatch=lambda: True,
    )
    assert await runtime.writes.issue_landing_receipt(42) == receipt
    return receipt


async def set_permission(runtime: Runtime, action: AutomationAction, allowed: bool) -> None:
    automation = runtime.services["automation"]
    assert isinstance(automation, AutomationService)
    policy = automation.config.repositories[0]
    actions = tuple(item for item in policy.automatic_actions if item != action)
    if allowed:
        actions = (*actions, action)
    changed = policy.model_copy(update={"automatic_actions": actions})
    await automation.update_config(automation.config.model_copy(update={"repositories": (changed,)}))


async def finish_job(jobs: JobsService, kind: str, receipt: landing.IssueLandingReceipt) -> None:
    prior = await jobs.deduped_job(kind, receipt.id)
    assert prior is not None
    assert (await jobs.wait(prior.job.id)).status is JobStatus.SUCCEEDED


@pytest.mark.parametrize(
    "output",
    [
        "No actionable regression.",
        '```forge-issue\n{"visibility":"public","title":"Incomplete"}\n```',
        PUBLIC.replace('"public"', '"private"'),
        PUBLIC.replace('"visibility":"public",', ""),
    ],
)
async def test_unpublishable_output_finishes_without_creating_a_follow_up(
    data_paths: DataPaths,
    checkout: Path,
    git: Git,
    model: ModelFixture,
    tracker: TrackerFixture,
    output: str,
) -> None:
    model.output = output
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git)
        await github.refresh(PROJECT)
        review = await jobs.deduped_job(REVIEW, receipt.id)
        assert review is not None
        assert (await jobs.wait(review.job.id)).status is JobStatus.SUCCEEDED
        await github.refresh(PROJECT)
        completed = await jobs.deduped_job(REVIEW, receipt.id)
        assert completed is not None and completed.result == {"finding": None}
        assert await jobs.deduped_job(PUBLICATION, receipt.id) is None
    assert model.calls == 1
    assert not tracker.created


async def test_accepted_publication_recovers_without_the_parent_or_a_new_model_call(
    data_paths: DataPaths,
    checkout: Path,
    git: Git,
    model: ModelFixture,
    tracker: TrackerFixture,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model.output = PUBLIC
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git)
        git(checkout, "switch", "main")
        git(checkout, "branch", "-D", "landed")
        (checkout / "later.txt").write_text("Another landed change\n")
        git.commit_all(checkout, "Advance target")
        (checkout / "sample.txt").write_text("Uncommitted change\n")
        await github.refresh(PROJECT)
        await finish_job(jobs, REVIEW, receipt)
        assert not tracker.created
    approval = receipt.approval
    assert approval.base_sha in model.prompts[0] and approval.head_sha in model.prompts[0]
    assert "Another landed change" not in model.prompts[0]

    async with opened(data_paths, checkout) as (runtime, github, jobs):
        audit = runtime.writes._audit

        async def interrupt(
            intent: _Intent,
            approval: Approval,
            phase: Phase,
            *,
            evidence: str | None = None,
            receipt: int | None = None,
            failure: str | None = None,
        ) -> None:
            if intent.action == "create-issue" and phase == "done":
                raise RuntimeError("synthetic interruption after tracker acceptance")
            await audit(intent, approval, phase, evidence=evidence, receipt=receipt, failure=failure)

        with monkeypatch.context() as patch:
            patch.setattr(runtime.writes, "_audit", interrupt)
            await github.refresh(PROJECT)
            published = await jobs.deduped_job(PUBLICATION, receipt.id)
            assert published is not None
            failed = await jobs.wait(published.job.id)
            assert failed.status is JobStatus.FAILED
            assert "synthetic interruption" in (failed.error or "")
        assert len(tracker.created) == 1
        assert await runtime.writes.agent_issue_origin(SLUG.lower(), 17) is None
        started = await runtime.db.fetch_one(
            "SELECT intent, evidence, phase FROM remote_write_audit WHERE action = 'create-issue'"
        )
        assert started is not None and started["phase"] == "started"
        await set_permission(runtime, "create-issue", False)

    tracker.parent_available = False
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        await github.refresh(PROJECT)
        recovered = await runtime.db.fetch_one(
            "SELECT intent, evidence, receipt FROM remote_write_audit WHERE action = 'create-issue' AND phase = 'done'"
        )
        assert recovered is not None and recovered["receipt"] == 17
        assert (recovered["intent"], recovered["evidence"]) == (started["intent"], started["evidence"])
        origin = await runtime.writes.agent_issue_origin(SLUG.lower(), 17)
        assert origin is not None and origin.landing is not None
        assert (origin.parent_number, origin.depth, origin.run_id) == (7, 1, f"post-merge:{receipt.id}")
        assert (origin.landing.parent_generation, origin.landing.receipt_id) == (3, receipt.id)
        assert (origin.landing.base_sha, origin.sha) == (approval.base_sha, approval.head_sha)
        assert await jobs.deduped_job(PUBLICATION, receipt.id) is None
        assert len(tracker.created) == 1

        agents = runtime.services["agents"]
        assert isinstance(agents, AgentsService)
        follow_up = await agents.issue_store.get(SLUG.lower(), 17)
        assert follow_up is not None and follow_up.lifecycle.stage is IssueStage.UNTRUSTED

        body = str(tracker.created[0]["body"])
        assert approval.base_sha in body and approval.head_sha in body
        tracker.created[0]["body"] = body.split("<!-- forge-dashboard-write:")[0].strip()
        respx_mock.get(f"{ISSUE_PATH}/17").respond(200, json=tracker.created[0])
        await set_permission(runtime, "create-issue", True)
        await github.refresh(PROJECT)
        await finish_job(jobs, PUBLICATION, receipt)
        await github.refresh(PROJECT)
        follow_up = await agents.issue_store.get(SLUG.lower(), 17)
        assert follow_up is not None and follow_up.lifecycle.stage is IssueStage.UNTRUSTED
    assert tracker.parent_reads == 1
    assert len(tracker.created) == 1 and model.calls == 1


@pytest.mark.parametrize("denial", ["usage limit", "quota ceiling"])
async def test_post_merge_review_requires_its_own_opt_in_and_quota(
    data_paths: DataPaths,
    checkout: Path,
    git: Git,
    model: ModelFixture,
    tracker: TrackerFixture,
    monkeypatch: pytest.MonkeyPatch,
    denial: str,
) -> None:
    monkeypatch.setattr("forge_dashboard.services.post_merge_reviews.QUOTA_RETRY_S", 0.5)
    if denial == "usage limit":
        model.allow_usage = False
    else:
        model.used_percent = 85
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git, opt_in=False)
        await set_permission(runtime, "review-branch", True)
        await set_permission(runtime, "review-outside-pr", True)
        await github.refresh(PROJECT)
        assert await jobs.deduped_job(REVIEW, receipt.id) is None

        await set_permission(runtime, "review-post-merge", True)
        for _ in range(MAX_POST_MERGE_ATTEMPTS + 1):
            await github.refresh(PROJECT)
        assert await jobs.deduped_job(REVIEW, receipt.id) is None
        assert await jobs.unsuccessful_attempts(REVIEW, receipt.id) == 0

        model.allow_usage = True
        automation = runtime.services["automation"]
        assert isinstance(automation, AutomationService)
        raised = QuotaPolicy(ceiling_percent=100, interactive_reserve_percent=1)
        await automation.update_config(automation.config.model_copy(update={"claude_quota": raised}))
        agents = runtime.services["agents"]
        assert isinstance(agents, AgentsService)
        async with jobs._semaphore("agent"):
            await github.refresh(PROJECT)
            queued = await jobs.deduped_job(REVIEW, receipt.id)
            assert queued is not None
            assert await agents.quota_demand("claude") == {SLUG.lower()}
            model.allow_usage = False
            model.denied = asyncio.Event()
        async with asyncio.timeout(5):
            await model.denied.wait()
        await asyncio.sleep(0.05)
        assert jobs.is_active(queued.job.id) and model.calls == 0
        assert not jobs._semaphore("agent").locked()

        model.allow_usage = True
        assert (await jobs.wait(queued.job.id)).status is JobStatus.SUCCEEDED
        assert await jobs.unsuccessful_attempts(REVIEW, receipt.id) == 0
    assert model.calls == 1 and not tracker.created


@pytest.mark.parametrize("failure", ["model", "diff size"])
async def test_a_failing_post_merge_review_stops_after_its_attempts(
    data_paths: DataPaths,
    checkout: Path,
    git: Git,
    model: ModelFixture,
    tracker: TrackerFixture,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    if failure == "model":
        review = model.review

        async def failing(sandbox: Sandbox, dispatch: ModelDispatch, *, model: str, prompt: str) -> str:
            await review(sandbox, dispatch, model=model, prompt=prompt)
            raise RuntimeError("synthetic model failure")

        monkeypatch.setattr("forge_dashboard.process.council_model.council_text", failing)
    else:
        monkeypatch.setattr("forge_dashboard.services.post_merge_reviews.REVIEW_DIFF_BYTES", 10)
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git)
        for _ in range(MAX_POST_MERGE_ATTEMPTS + 2):
            await github.refresh(PROJECT)
            for job_id in [
                row["id"] for row in await runtime.db.fetch_all("SELECT id FROM jobs WHERE kind = ?", (REVIEW,))
            ]:
                assert (await jobs.wait(job_id)).status is JobStatus.FAILED
        assert await jobs.unsuccessful_attempts(REVIEW, receipt.id) == MAX_POST_MERGE_ATTEMPTS
    assert model.calls == (MAX_POST_MERGE_ATTEMPTS if failure == "model" else 0)
    assert not tracker.created


@pytest.mark.parametrize("change", ["review permission", "origin", "pause"])
async def test_queued_review_rechecks_consent_and_checkout_at_model_dispatch(
    data_paths: DataPaths, checkout: Path, git: Git, model: ModelFixture, tracker: TrackerFixture, change: str
) -> None:
    model.allow_confirm = asyncio.Event()
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git)
        await github.refresh(PROJECT)
        review = await jobs.deduped_job(REVIEW, receipt.id)
        assert review is not None
        async with asyncio.timeout(5):
            await model.before_confirm.wait()
        if change == "review permission":
            await set_permission(runtime, "review-post-merge", False)
        elif change == "origin":
            git(checkout, "remote", "set-url", "origin", "https://github.com/fixture/other.git")
        else:
            scheduler = runtime.services["scheduler"]
            assert isinstance(scheduler, SchedulerService)
            await scheduler.update_config(scheduler.config.model_copy(update={"paused": True}))
        model.allow_confirm.set()
        denied = await jobs.wait(review.job.id)
        assert denied.status is JobStatus.FAILED
    assert model.calls == 0 and not tracker.created


async def test_publication_requires_create_permission_and_rechecks_review_permission(
    data_paths: DataPaths,
    checkout: Path,
    git: Git,
    model: ModelFixture,
    tracker: TrackerFixture,
    respx_mock: respx.MockRouter,
) -> None:
    model.output = PUBLIC
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git, allow_create=False)
        await github.refresh(PROJECT)
        await finish_job(jobs, REVIEW, receipt)
        await github.refresh(PROJECT)
        assert await jobs.deduped_job(PUBLICATION, receipt.id) is None
        assert not tracker.created and tracker.parent_reads == 0

        async def revoke_review(_: httpx.Request) -> httpx.Response:
            await set_permission(runtime, "review-post-merge", False)
            return httpx.Response(200, json={"id": 123})

        respx_mock.get("/user").mock(side_effect=revoke_review)
        await set_permission(runtime, "create-issue", True)
        await github.refresh(PROJECT)
        starting = await jobs.deduped_job(PUBLICATION, receipt.id)
        assert starting is not None
        denied = await jobs.wait(starting.job.id)
        assert denied.status is JobStatus.FAILED and "current opt-in" in (denied.error or "")
        assert not tracker.created

        await set_permission(runtime, "review-post-merge", True)
        respx_mock.get("/user").respond(200, json={"id": 123})
        await github.refresh(PROJECT)
        await finish_job(jobs, PUBLICATION, receipt)
    assert len(tracker.created) == 1 and model.calls == 1


async def test_post_merge_follow_up_stops_at_the_existing_lineage_limit(
    data_paths: DataPaths, checkout: Path, git: Git, model: ModelFixture, tracker: TrackerFixture
) -> None:
    model.output = PUBLIC
    tracker.next_number = 7 - MAX_AGENT_ISSUE_DEPTH + 1
    async with opened(data_paths, checkout) as (runtime, github, jobs):
        receipt = await confirm_landing(runtime, checkout, git)
        first = tracker.next_number - 1
        for number in range(first, 7):
            new = await github.submit_agent_issue(
                PROJECT,
                SLUG.lower(),
                AgentIssueReport(title=f"Ancestor report {number}", body="A fixture report."),
                run_id=f"fixture-{number}",
                sha=receipt.approval.head_sha,
                parent=VouchSubject(
                    number=number,
                    state="open",
                    author=OWNER,
                    title="Parent fixture",
                    body="Parent details",
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                ),
            )
            assert new == number + 1

        await github.refresh(PROJECT)
        await finish_job(jobs, REVIEW, receipt)
        await github.refresh(PROJECT)
        await finish_job(jobs, PUBLICATION, receipt)
        skipped = await jobs.deduped_job(PUBLICATION, receipt.id)
        assert skipped is not None and skipped.result is None
        assert "depth limit" in (skipped.job.summary or "")
        await github.refresh(PROJECT)
        again = await jobs.deduped_job(PUBLICATION, receipt.id)
        assert again is not None and again.job.id == skipped.job.id
    assert len(tracker.created) == MAX_AGENT_ISSUE_DEPTH and model.calls == 1
