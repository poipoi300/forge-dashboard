"""Remote writes are dispatched only after audit and recover at the remote after a restart."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import test_github_service
from conftest import Git, write_hook
from pydantic import JsonValue
from test_github_service import issue_json

from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.core.service import ActionError
from forge_dashboard.domain.agent_issue import MAX_AGENT_ISSUE_DEPTH, AgentIssueOrigin, AgentIssueReport
from forge_dashboard.domain.vouch import VouchSubject
from forge_dashboard.github.auth import AuthSource, GitHubAuth
from forge_dashboard.github.client import GitHubClient, GitHubError
from forge_dashboard.services.automation import AutomationConfig, AutomationService, RepoAutomationPolicy
from forge_dashboard.write_broker import request_intent, write_scope


class Restart(BaseException):
    """A process death between the remote reply and the audit commit."""


@asynccontextmanager
async def opened(paths: DataPaths) -> AsyncIterator[tuple[Runtime, AutomationService]]:
    runtime = Runtime(paths)
    automation = AutomationService(runtime)
    runtime.register([automation])
    await runtime.start()
    try:
        yield runtime, automation
    finally:
        await runtime.stop()


@asynccontextmanager
async def github(runtime: Runtime) -> AsyncIterator[GitHubClient]:
    api = GitHubClient(runtime.db, GitHubAuth(AuthSource.ENVIRONMENT, "credential-that-must-stay-private"))
    try:
        yield api
    finally:
        await api.aclose()


def fail_on_completion(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    audit = runtime.writes._audit

    async def complete(*args: Any, **kwargs: Any) -> None:
        if args[2] == "done":
            raise Restart
        await audit(*args, **kwargs)

    monkeypatch.setattr(runtime.writes, "_audit", complete)


async def phases(runtime: Runtime) -> list[tuple[str, str]]:
    rows = await runtime.db.fetch_all("SELECT approval, phase FROM remote_write_audit ORDER BY id")
    return [(row["approval"], row["phase"]) for row in rows]


async def allow_agent_reports(automation: AutomationService) -> None:
    await automation.update_config(
        AutomationConfig(
            repositories=(
                RepoAutomationPolicy(
                    repo="o/r",
                    owner="owner",
                    enabled=True,
                    automatic_actions=("create-issue",),
                    provider_route="codex",
                ),
            )
        )
    )


async def confirm_report() -> None:
    pass


@pytest.mark.parametrize("wrong_repo", [False, True])
async def test_approved_report_recovers_only_a_receipt_bound_to_its_draft(
    data_paths: DataPaths, wrong_repo: bool
) -> None:
    path = "https://api.github.com/repos/o/r/issues"
    report = AgentIssueReport(title="Reviewed task", body="Draft approved by the maintainer.")
    recovered: dict[str, object] = {}
    rejected: dict[str, object] = {}

    def wrong_reply(request: httpx.Request) -> httpx.Response:
        outgoing = json.loads(request.content)
        recovered.update(
            issue_json(17, report.title, body=outgoing["body"]),
            html_url="https://github.com/o/r/issues/17",
            created_at=datetime.now(UTC).isoformat(),
        )
        wrong = (
            {"html_url": "https://github.com/o/other/issues/17"}
            if wrong_repo
            else {"body": outgoing["body"].replace(report.body, "An unrelated draft", 1)}
        )
        rejected.update(recovered, **wrong)
        return httpx.Response(201, json=rejected)

    async with opened(data_paths) as (runtime, _), github(runtime) as api:

        async def submit(sha: str) -> int:
            receipt = await runtime.writes.submit_agent_issue(
                api,
                "o/r",
                report,
                run_id="reviewed-entry",
                sha=sha,
                parent=None,
                before_write=confirm_report,
                approved=True,
            )
            return receipt.number

        with respx.mock(assert_all_called=False) as router:
            create = router.post(path).mock(side_effect=wrong_reply)
            router.get("https://api.github.com/user").respond(200, json={"id": 123})
            listing = router.route(method="GET", host="api.github.com", path="/repos/o/r/issues").respond(200, json=[])
            unrelated = router.get(f"{path}/17").respond(200, json=issue_json(17, "Unrelated issue"))
            with write_scope(None, automatic=True), pytest.raises(ActionError, match="cannot approve"):
                await submit("1" * 40)
            with pytest.raises(GitHubError, match="approved draft"):
                await submit("1" * 40)
            assert await phases(runtime) == [("explicit", "started"), ("explicit", "failed")]
            listing.respond(200, json=[rejected])
            with pytest.raises(ActionError, match="no confirmed GitHub receipt"):
                await submit("2" * 40)
            assert not unrelated.called
            listing.respond(200, json=[recovered])
            assert await submit("2" * 40) == 17
            assert await runtime.writes.agent_issue_numbers("o/r") == {17}
            assert await runtime.writes.other_approved_issue_receipts("o/r", "reviewed-", "another") == [17]
            assert create.call_count == 1


def source_issue(number: int, *, edited: bool = False) -> VouchSubject:
    now = datetime.now(UTC)
    return VouchSubject(
        number=number,
        title=f"Issue {number}",
        body="Maintainer description",
        author_id=123,
        created_at=now,
        updated_at=now,
        last_edited_at=now if edited else None,
    )


def stamped(issue: dict[str, object], at: datetime) -> dict[str, object]:
    """Date a fixture issue the way GitHub does: when its create request arrived."""
    stamp = at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**issue, "created_at": stamp, "updated_at": stamp}


@pytest.mark.parametrize(
    "text",
    [
        None,
        'A tool printed { "title": "A bug", "body": "Evidence" }',
        '```forge-issue\n{"title":"A bug","body":"Evidence","repo":"else/where"}\n```',
        '```forge-issue\n{"title":"A bug","body":""}\n```',
        '```forge-issue\n{"title":"A bug","body":"Evidence"}\n```\nExample above.',
    ],
)
def test_agent_report_requires_a_terminal_block_with_only_title_and_body(text: str | None) -> None:
    assert AgentIssueReport.from_result(text) is None


# A slow lane imports the shared fixtures minutes before this test runs; recovery must not depend on that.
@pytest.mark.parametrize("import_lag", [timedelta(0), timedelta(minutes=6)], ids=["fresh", "slow-lane"])
async def test_agent_report_reconciles_after_restart_and_after_close(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch, import_lag: timedelta
) -> None:
    monkeypatch.setattr(test_github_service, "NOW", test_github_service.NOW - import_lag)
    path = "https://api.github.com/repos/o/r/issues"
    report = AgentIssueReport(title="Checks omit the report", body="The fixture produced no report.")
    sha = "1" * 40
    posted: list[datetime] = []

    def create_issue(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        posted.append(datetime.now(UTC))
        return httpx.Response(201, json=stamped(issue_json(8, body["title"], body=body["body"]), posted[-1]))

    with respx.mock(assert_all_called=False) as router:
        create = router.post(path).mock(side_effect=create_issue)
        router.get(path, params={"state": "open"}).respond(200, json=[])
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        async with opened(data_paths) as (runtime, automation), github(runtime) as api:
            await allow_agent_reports(automation)
            fail_on_completion(runtime, monkeypatch)
            with pytest.raises(Restart):
                await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id="run", sha=sha, parent=source_issue(7), before_write=confirm_report
                )
            assert await phases(runtime) == [("policy", "started")]

        submitted = json.loads(create.calls.last.request.content)
        assert f"run `run` at commit `{sha}`." in submitted["body"]
        assert "Found while working on #7." in submitted["body"]
        closed = stamped(issue_json(8, report.title, state="closed", body=submitted["body"]), posted[-1])
        copied = {**closed, "number": 9, "user": {"id": 456, "login": "copier"}}
        altered = {**closed, "number": 10, "title": "Altered title"}
        unrelated = stamped(issue_json(11, "A later issue"), posted[-1] + timedelta(days=1))
        listing = router.get(path, params={"state": "all"}).respond(200, json=[copied, altered, unrelated])
        router.get(f"{path}/8").respond(200, json={**closed, "body": "Edited after close"})

        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            assert await runtime.writes.recover_agent_issues(api, "o/r") == {10}
            future = source_issue(11, edited=True).model_copy(
                update={"created_at": datetime.now(UTC) + timedelta(days=1)}
            )
            assert not await runtime.writes.may_be_pending_agent_issue("o/r", future)
            assert await runtime.writes.agent_issue_numbers("o/r") == set()
            with pytest.raises(ActionError, match="no confirmed GitHub receipt"):
                await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id="run", sha=sha, parent=source_issue(7), before_write=confirm_report
                )
            with pytest.raises(ActionError, match="parent issue's agent origin"):
                await runtime.writes.submit_agent_issue(
                    api,
                    "o/r",
                    report,
                    run_id="other",
                    sha=sha,
                    parent=source_issue(8, edited=True),
                    before_write=confirm_report,
                )
            listing.respond(200, json=[copied, altered, closed])
            assert not await runtime.writes.recover_agent_issues(api, "o/r")
            for _ in range(2):
                issue = await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id="run", sha=sha, parent=source_issue(7), before_write=confirm_report
                )
                assert issue.number == 8
            assert await phases(runtime) == [("policy", "started"), ("policy", "done")]
            assert await runtime.writes.agent_issue_numbers("o/r") == {8}
            assert await runtime.writes.was_created_by_dashboard("o/r", 8, "Edited after close")
        assert create.call_count == 1


async def test_agent_reports_match_existing_open_issues_and_honor_policy(data_paths: DataPaths) -> None:
    path = "https://api.github.com/repos/o/r/issues"
    report = AgentIssueReport(title="Inconsistent exit status", body="Reproduced in the fixture.")

    async with opened(data_paths) as (runtime, automation), github(runtime) as api:
        with respx.mock(assert_all_called=False) as router:
            create = router.post(path).respond(201, json=issue_json(9, report.title))
            listing = router.get(path).respond(
                200,
                json=[
                    issue_json(4, report.title, pull_request=True),
                    issue_json(5, report.title, state="closed"),
                    issue_json(7, "INCONSISTENT   exit status"),
                ],
            )
            with pytest.raises(ActionError, match="create-issue needs approval"):
                await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id="one", sha="1" * 40, parent=None, before_write=confirm_report
                )
            assert not listing.called
            await allow_agent_reports(automation)
            for run_id in ("one", "two"):
                issue = await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id=run_id, sha="1" * 40, parent=None, before_write=confirm_report
                )
                assert issue.number == 7
            listing.respond(200, json=[])
            router.get(f"{path}/7").respond(200, json=issue_json(7, report.title, state="closed"))
            replay = await runtime.writes.submit_agent_issue(
                api, "o/r", report, run_id="one", sha="1" * 40, parent=None, before_write=confirm_report
            )
            assert replay.number == 7 and replay.state == "closed"
            with pytest.raises(ActionError, match="already used with a different target or payload"):
                await runtime.writes.submit_agent_issue(
                    api,
                    "o/r",
                    report.model_copy(update={"title": "Different report"}),
                    run_id="one",
                    sha="1" * 40,
                    parent=None,
                    before_write=confirm_report,
                )
            assert not await runtime.writes.was_created_by_dashboard("o/r", 7, "")
            assert not create.called


async def test_agent_report_chain_stops_at_depth_limit_even_after_body_edits(data_paths: DataPaths) -> None:
    path = "https://api.github.com/repos/o/r/issues"
    created: list[dict[str, object]] = []

    def create_issue(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        issue = issue_json(len(created) + 2, body["title"], body=body["body"])
        created.append(issue)
        return httpx.Response(201, json=issue)

    with respx.mock(assert_all_called=False) as router:
        create = router.post(path).mock(side_effect=create_issue)
        router.get(path).mock(side_effect=lambda _: httpx.Response(200, json=created))
        router.get("https://api.github.com/user").respond(200, json={"id": 123})
        async with opened(data_paths) as (runtime, automation), github(runtime) as api:
            await allow_agent_reports(automation)
            for depth in range(1, MAX_AGENT_ISSUE_DEPTH + 1):
                issue = await runtime.writes.submit_agent_issue(
                    api,
                    "o/r",
                    AgentIssueReport(title=f"Follow-up {depth}", body="Found by implementing the parent."),
                    run_id=f"run-{depth}",
                    sha="2" * 40,
                    parent=source_issue(depth, edited=True),
                    before_write=confirm_report,
                )
                assert issue.number == depth + 1
            with pytest.raises(ActionError, match="depth limit"):
                await runtime.writes.submit_agent_issue(
                    api,
                    "o/r",
                    AgentIssueReport(title="One more follow-up", body="The chain would keep going."),
                    run_id="too-deep",
                    sha="3" * 40,
                    parent=source_issue(issue.number, edited=True),
                    before_write=confirm_report,
                )
            rows = await runtime.db.fetch_all(
                "SELECT json_extract(evidence, '$.origin') AS origin FROM remote_write_audit "
                "WHERE phase = 'done' ORDER BY id"
            )
            origins = [AgentIssueOrigin.model_validate_json(row["origin"]) for row in rows]
            assert [(origin.parent_number, origin.depth) for origin in origins] == [(1, 1), (2, 2), (3, 3)]
        assert create.call_count == MAX_AGENT_ISSUE_DEPTH


async def test_agent_report_retries_a_rejected_post_or_preflight_failure(data_paths: DataPaths) -> None:
    path = "https://api.github.com/repos/o/r/issues"
    report = AgentIssueReport(title="Broken check", body="The fixture reproduces it.")

    async def stale_source() -> None:
        raise ActionError("the source changed before posting", 409)

    with respx.mock(assert_all_called=False) as router:
        router.get(path, params={"state": "open"}).respond(200, json=[])
        viewer = router.get("https://api.github.com/user").respond(200, json={"id": 123})
        create = router.post(path).respond(422, json={"message": "Validation failed"})
        async with opened(data_paths) as (runtime, automation), github(runtime) as api:
            await allow_agent_reports(automation)
            with pytest.raises(ActionError, match="source changed"):
                await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id="same", sha="1" * 40, parent=None, before_write=stale_source
                )
            assert not create.called
            with pytest.raises(GitHubError, match="Validation failed"):
                await runtime.writes.submit_agent_issue(
                    api, "o/r", report, run_id="same", sha="1" * 40, parent=None, before_write=confirm_report
                )
            assert not await runtime.writes.recover_agent_issues(api, "o/r")
            create.respond(201, json=issue_json(9, report.title))
            created = await runtime.writes.submit_agent_issue(
                api, "o/r", report, run_id="same", sha="1" * 40, parent=None, before_write=confirm_report
            )
            assert created.number == 9 and create.call_count == 2 and viewer.call_count == 3


@pytest.mark.parametrize("advanced", [False, True])
async def test_push_recovers_after_restart_without_running_the_push_hook_twice(
    data_paths: DataPaths,
    git: Git,
    tmp_path: Path,
    make_project: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    advanced: bool,
) -> None:
    checkout = make_project("Push")
    remote = git.init(tmp_path / "remote.git", bare=True)
    git(checkout, "remote", "add", "origin", str(remote))
    write_hook(
        checkout / ".git" / "hooks" / "pre-push",
        '#!/bin/sh\nread -r ref rest\nprintf "%s %s\\n" "$1" "$ref" >> push-count\n',
    )
    sha = git(checkout, "rev-parse", "HEAD")
    async with opened(data_paths) as (runtime, _):
        fail_on_completion(runtime, monkeypatch)
        with pytest.raises(Restart):
            await runtime.writes.push(checkout, "origin", "main", approved=True, set_upstream=True)
        assert await phases(runtime) == [("explicit", "started")]
        assert git(remote, "rev-parse", "main") == sha
        # The remote can acknowledge the push before Git updates the local tracking ref.
        git(checkout, "update-ref", "-d", "refs/remotes/origin/main")

    remote_head = sha
    if advanced:
        git(tmp_path, "clone", str(remote), "writer")
        writer = tmp_path / "writer"
        (writer / "advance.txt").write_text("a newer remote commit", encoding="utf-8")
        remote_head = git.commit_all(writer, "Advance remote")
        git(writer, "push", "origin", "main")
        assert not git(checkout, "rev-parse", "--verify", "-q", f"{remote_head}^{{commit}}", check=False)

    async with opened(data_paths) as (runtime, _):
        with write_scope("new dialog after restart"):
            assert await runtime.writes.push(checkout, "origin", "main", approved=True, set_upstream=True) is None
        assert await phases(runtime) == [("explicit", "started"), ("explicit", "done")]
        assert git(checkout, "rev-parse", "@{upstream}") == remote_head
    assert (checkout / "push-count").read_text(encoding="utf-8").splitlines() == ["origin refs/heads/main"]


async def test_policy_uses_push_url_and_journals_denial_without_credentials(
    data_paths: DataPaths, git: Git, make_project: Callable[..., Path]
) -> None:
    checkout = make_project("Policy")
    git(checkout, "remote", "add", "origin", "https://github.com/allowed/fetch")
    git(checkout, "remote", "set-url", "--push", "origin", "https://user:secret@github.com/other/target.git")
    git(
        checkout,
        "config",
        "url.https://user:secret@github.com/final/target.git.insteadOf",
        "https://user:secret@github.com/other/target.git",
    )
    async with opened(data_paths) as (runtime, automation):
        await automation.update_config(
            AutomationConfig(
                repositories=(
                    RepoAutomationPolicy(
                        repo="allowed/fetch",
                        owner="allowed",
                        enabled=True,
                        automatic_actions=("push",),
                        provider_route="codex",
                    ),
                )
            )
        )
        with pytest.raises(ActionError, match="push needs approval for final/target") as denied:
            await runtime.writes.push(checkout, "origin", "main", approved=False)
        assert denied.value.status == 403
        entries = await runtime.db.fetch_all("SELECT * FROM remote_write_audit")
        assert len(entries) == 1 and (entries[0]["approval"], entries[0]["phase"]) == ("denied", "failed")
        assert "secret" not in str(tuple(entries[0]))


async def test_git_failure_is_audited_and_a_retry_can_dispatch(
    data_paths: DataPaths, git: Git, tmp_path: Path, make_project: Callable[..., Path]
) -> None:
    checkout = make_project("Retry")
    remote = git.init(tmp_path / "retry.git", bare=True)
    git(checkout, "remote", "add", "origin", str(remote))
    hook = write_hook(remote / "hooks" / "pre-receive", "#!/bin/sh\necho private >&2\nexit 1\n")
    async with opened(data_paths) as (runtime, _):
        assert await runtime.writes.push(checkout, "origin", "main", approved=True) == "git push exited 1"
        assert git(remote, "branch", "--list", "main") == ""
        hook.unlink()
        assert await runtime.writes.push(checkout, "origin", "main", approved=True) is None
        assert await phases(runtime) == [
            ("explicit", "started"),
            ("explicit", "failed"),
            ("explicit", "started"),
            ("explicit", "done"),
        ]


async def test_pull_request_recovers_after_restart_even_if_already_closed(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    body: dict[str, JsonValue] = {"head": "feature", "base": "main", "title": "Fix it", "body": "Details"}
    path = "https://api.github.com/repos/o/r/pulls"
    with respx.mock(assert_all_called=False) as router:
        create = router.post(path).respond(201, json={"number": 9})
        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            fail_on_completion(runtime, monkeypatch)
            with pytest.raises(Restart):
                await runtime.writes.github(api, "o/r", "open-pull-request", body, lambda item: item, approved=True)
            assert await phases(runtime) == [("explicit", "started")]
        submitted = json.loads(create.calls.last.request.content)
        listing = router.get(
            path,
            params={
                "head": "o:feature",
                "base": "main",
                "state": "all",
                "page": 1,
                "per_page": 100,
            },
        ).respond(
            200,
            json=[
                {"number": 2, "body": "unrelated PR from the same branches"},
                {"number": 9, "body": submitted["body"], "state": "closed"},
            ],
        )
        receipt = router.get(f"{path}/9").respond(200, json={"number": 9, "state": "closed"})
        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            for _ in range(2):
                pull = await runtime.writes.github(
                    api, "o/r", "open-pull-request", body, lambda item: item, approved=True
                )
                assert isinstance(pull, dict) and pull["number"] == 9
            assert await phases(runtime) == [("explicit", "started"), ("explicit", "done")]
        assert (listing.call_count, create.call_count, receipt.call_count) == (1, 1, 1)


async def test_concurrent_retries_share_one_write_and_a_new_intent_can_repeat_it(data_paths: DataPaths) -> None:
    path = "https://api.github.com/repos/o/r/issues/1/comments"
    started = asyncio.Event()

    async def post(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and await phases(runtime)
        started.set()
        return httpx.Response(201, json={"id": 8})

    with respx.mock(assert_all_called=False) as router:
        create = router.post(path).mock(side_effect=post)
        read = router.get("https://api.github.com/repos/o/r/issues/comments/8").respond(200, json={"id": 8})
        async with opened(data_paths) as (runtime, _), github(runtime) as api:

            async def comment() -> JsonValue:
                return await runtime.writes.github(
                    api,
                    "o/r",
                    "comment",
                    {"body": "Same content"},
                    lambda item: item,
                    approved=True,
                    number=1,
                )

            first, second = await asyncio.gather(comment(), comment())
            assert started.is_set() and first == second == {"id": 8}
            token = request_intent.set("another deliberate comment")
            try:
                assert await comment() == {"id": 8}
            finally:
                request_intent.reset(token)
            assert await phases(runtime) == [("explicit", "started"), ("explicit", "done")] * 2
        assert (create.call_count, read.call_count) == (2, 1)


async def test_github_mutation_does_not_follow_a_redirect_to_a_different_repo(data_paths: DataPaths) -> None:
    path = "https://api.github.com/repos/o/r/issues/1"
    elsewhere = "https://api.github.com/repos/other/target/issues/1"
    async with opened(data_paths) as (runtime, _), github(runtime) as api:
        with respx.mock(assert_all_called=False) as router:
            router.patch(path).respond(307, headers={"Location": elsewhere})
            redirect = router.patch(elsewhere).respond(200, json={"number": 1})
            with pytest.raises(GitHubError, match="redirected the write"):
                await runtime.writes.github(
                    api,
                    "o/r",
                    "close-issue",
                    {"state": "closed"},
                    lambda item: item,
                    approved=True,
                    number=1,
                )
            assert redirect.call_count == 0
        assert await phases(runtime) == [("explicit", "started"), ("explicit", "failed")]


async def test_git_push_disables_redirects_at_the_effective_url(
    data_paths: DataPaths, git: Git, make_project: Callable[..., Path]
) -> None:
    seen: list[str] = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        headers = await reader.readuntil(b"\r\n\r\n")
        seen.append(headers.splitlines()[0].decode())
        writer.write(b"HTTP/1.1 307 Redirect\r\nLocation: /elsewhere/info/refs\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", port=0)
    async with server, opened(data_paths) as (runtime, _):
        port = server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/planned"
        checkout = make_project("Redirect")
        git(checkout, "remote", "add", "origin", url)
        git(checkout, "config", f"http.{url}.followRedirects", "true")
        assert await runtime.writes.push(checkout, "origin", "main", approved=True) == "git push exited 128"
    assert seen == ["GET /planned/info/refs?service=git-receive-pack HTTP/1.1"]


async def test_reusing_a_push_key_cannot_dispatch_a_new_commit(
    data_paths: DataPaths, git: Git, tmp_path: Path, make_project: Callable[..., Path]
) -> None:
    checkout = make_project("Pinned")
    remote = git.init(tmp_path / "pinned.git", bare=True)
    git(checkout, "remote", "add", "origin", str(remote))
    original = git(checkout, "rev-parse", "HEAD")
    with write_scope("selected push"):
        async with opened(data_paths) as (runtime, _):
            assert await runtime.writes.push(checkout, "origin", "main", approved=True) is None
            (checkout / "other.txt").write_text("new commit", encoding="utf-8")
            git.commit_all(checkout, "New commit")
            with pytest.raises(ActionError, match="different target or payload") as conflict:
                await runtime.writes.push(checkout, "origin", "main", approved=True)
            assert conflict.value.status == 409
    assert git(remote, "rev-parse", "main") == original


async def test_reusing_a_push_key_cannot_write_to_an_added_destination(
    data_paths: DataPaths, git: Git, tmp_path: Path, make_project: Callable[..., Path]
) -> None:
    checkout = make_project("Pinned remotes")
    original = git.init(tmp_path / "original.git", bare=True)
    added = git.init(tmp_path / "added.git", bare=True)
    git(checkout, "remote", "add", "origin", str(original))
    with write_scope("selected destinations"):
        async with opened(data_paths) as (runtime, _):
            assert await runtime.writes.push(checkout, "origin", "main", approved=True) is None
            assert await runtime.writes.push(checkout, "origin", "main", approved=True) is None
            git(checkout, "remote", "set-url", "--add", "--push", "origin", str(original))
            git(checkout, "remote", "set-url", "--add", "--push", "origin", str(added))
            with pytest.raises(ActionError, match="different target or payload"):
                await runtime.writes.push(checkout, "origin", "main", approved=True)
    assert git(added, "branch", "--list", "main") == ""


async def test_reusing_a_pull_key_cannot_open_against_a_new_base(data_paths: DataPaths) -> None:
    body: dict[str, JsonValue] = {"head": "feature", "base": "main", "title": "Title", "body": ""}
    path = "https://api.github.com/repos/o/r/pulls"
    with respx.mock(assert_all_called=False) as router, write_scope("open a pull"):
        create = router.post(path).respond(201, json={"number": 9})
        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            await runtime.writes.github(api, "o/r", "open-pull-request", body, lambda item: item, approved=True)
            with pytest.raises(ActionError, match="different target or payload"):
                await runtime.writes.github(
                    api,
                    "o/r",
                    "open-pull-request",
                    {**body, "base": "trunk"},
                    lambda item: item,
                    approved=True,
                )
        assert create.call_count == 1


async def test_scheduled_github_action_does_not_inherit_a_manual_approval(data_paths: DataPaths) -> None:
    async with opened(data_paths) as (runtime, _), github(runtime) as api:
        with respx.mock() as router, write_scope("scheduled", automatic=True):
            with pytest.raises(ActionError, match="create-issue needs approval") as denied:
                await runtime.writes.github(
                    api,
                    "o/r",
                    "create-issue",
                    {"title": "Scheduled", "body": ""},
                    lambda item: item,
                    approved=True,
                )
            assert denied.value.status == 403 and not router.calls
        assert await phases(runtime) == [("denied", "failed")]


async def test_interrupted_rerun_waits_for_github_to_report_the_new_attempt(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = {
        "id": 3,
        "workflow_id": 4,
        "run_number": 1,
        "run_attempt": 1,
        "event": "push",
        "head_sha": "a" * 40,
        "status": "completed",
        "html_url": "https://github.com/o/r/actions/runs/3",
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:01Z",
    }
    path = "https://api.github.com/repos/o/r/actions/runs/3"

    async def rerun(runtime: Runtime, api: GitHubClient) -> None:
        await runtime.writes.github(api, "o/r", "rerun-failed-jobs", {}, lambda _: None, approved=True, number=3)

    with respx.mock(assert_all_called=False) as router:
        read = router.get(path).respond(200, json=run)
        mutate = router.post(f"{path}/rerun-failed-jobs").respond(201, json={})
        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            fail_on_completion(runtime, monkeypatch)
            with pytest.raises(Restart):
                await rerun(runtime, api)

        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            with pytest.raises(ActionError, match="has not settled"):
                await rerun(runtime, api)
            read.respond(200, json={**run, "run_attempt": 2, "status": "queued"})
            await rerun(runtime, api)
            assert await phases(runtime) == [("explicit", "started"), ("explicit", "done")]
        assert mutate.call_count == 1


async def test_label_recovery_matches_the_remote_set_and_allows_a_later_update(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "https://api.github.com/repos/o/r/issues/2/labels"
    labels = [{"name": "P1"}, {"name": "bug"}]

    async def set_labels(runtime: Runtime, api: GitHubClient) -> JsonValue:
        return await runtime.writes.github(
            api,
            "o/r",
            "set-labels",
            {"labels": ["bug", "p1"]},
            lambda item: item,
            approved=True,
            number=2,
        )

    with respx.mock(assert_all_called=False) as router:
        update = router.put(path).respond(200, json=labels)
        read = router.get(path).respond(200, json=labels)
        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            fail_on_completion(runtime, monkeypatch)
            with pytest.raises(Restart):
                await set_labels(runtime, api)
        async with opened(data_paths) as (runtime, _), github(runtime) as api:
            assert await set_labels(runtime, api) == labels
            assert update.call_count == 1
            read.respond(200, json=[])
            assert await set_labels(runtime, api) == labels
            assert update.call_count == 2


async def test_force_push_retry_keeps_the_original_lease_after_tracking_advances(
    data_paths: DataPaths, git: Git, tmp_path: Path, make_project: Callable[..., Path]
) -> None:
    checkout = make_project("Lease")
    remote = git.init(tmp_path / "lease.git", bare=True)
    git(checkout, "remote", "add", "origin", str(remote))
    git(checkout, "push", "-u", "origin", "main")
    original = git(checkout, "rev-parse", "HEAD")
    git(tmp_path, "clone", str(remote), "writer")
    writer = tmp_path / "writer"
    (writer / "their.txt").write_text("theirs", encoding="utf-8")
    their_commit = git.commit_all(writer, "Remote change")
    git(writer, "push", "origin", "main")
    (checkout / "our.txt").write_text("ours", encoding="utf-8")
    git.commit_all(checkout, "Local change")

    async with opened(data_paths) as (runtime, _):
        for _ in range(2):
            assert "exited" in (
                await runtime.writes.push(checkout, "origin", "main", approved=True, force_with_lease=True) or ""
            )
            git(checkout, "fetch", "origin")
        entries = await runtime.db.fetch_all("SELECT evidence FROM remote_write_audit ORDER BY id")
        assert [row["evidence"] for row in entries] == [original] * 4
    assert git(remote, "rev-parse", "main") == their_commit


async def test_push_checks_every_destination_and_then_supports_an_explicit_fanout(
    data_paths: DataPaths, git: Git, tmp_path: Path, make_project: Callable[..., Path]
) -> None:
    checkout = make_project("Fanout")
    first = git.init(tmp_path / "first.git", bare=True)
    second = git.init(tmp_path / "second.git", bare=True)
    git(checkout, "remote", "add", "origin", str(first))
    git(checkout, "remote", "set-url", "--add", "--push", "origin", str(first))
    git(checkout, "remote", "set-url", "--add", "--push", "origin", str(second))
    git(checkout, "config", "push.followTags", "true")
    git(checkout, "tag", "-am", "Local only", "local")
    async with opened(data_paths) as (runtime, _):
        with pytest.raises(ActionError, match="push needs approval"):
            await runtime.writes.push(checkout, "origin", "main", approved=False)
        assert git(first, "branch", "--list", "main") == ""
        assert git(second, "branch", "--list", "main") == ""
        assert await runtime.writes.push(checkout, "origin", "main", approved=True) is None
        assert await phases(runtime) == [
            ("denied", "failed"),
            ("explicit", "started"),
            ("explicit", "done"),
            ("explicit", "started"),
            ("explicit", "done"),
        ]
    assert git(first, "rev-parse", "main") == git(second, "rev-parse", "main")
    assert git(first, "tag") == git(second, "tag") == ""
