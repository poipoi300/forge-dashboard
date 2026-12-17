"""Scanner reports cross into dashboard storage only as redacted findings."""

import json
import logging
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import Git
from pydantic import JsonValue
from test_github_service import issue_json

from forge_dashboard.api.app import create_app
from forge_dashboard.container import build_runtime
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.service import ActionError
from forge_dashboard.github.auth import AuthSource, GitHubAuth
from forge_dashboard.services.automation import AutomationConfig, AutomationService, RepoAutomationPolicy
from forge_dashboard.services.github import GitHubService
from forge_dashboard.services.projects import ProjectRecord, ProjectsService
from forge_dashboard.services.security_findings import SecurityFindingsService, _redacted_bundle
from forge_dashboard.write_broker import write_scope

API = "/api/services/security-findings/actions"
ORIGIN = "https://github.com/test-owner/test-project"
ISSUES = "https://api.github.com/repos/test-owner/test-project/issues"
PROJECT = {"project_id": "fixture"}
CANARY = "synthetic-" + "private-scan-content"


@pytest.fixture
async def security_app(
    data_paths: DataPaths, tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[httpx.AsyncClient, Path, Path, str]]:
    repo = git.init(tmp_path / "fixture")
    (repo / "fixture.txt").write_text("Synthetic scan fixture\n")
    sha = git.commit_all(repo, "Add scan fixture")
    git(repo, "remote", "add", "origin", ORIGIN)
    runtime = build_runtime(data_paths)
    projects = runtime.services["projects"]
    github = runtime.services["github"]
    automation = runtime.services["automation"]
    assert isinstance(projects, ProjectsService)
    assert isinstance(github, GitHubService)
    assert isinstance(automation, AutomationService)
    record = ProjectRecord("fixture", repo, "managed", None, (), False, True)
    monkeypatch.setattr(projects, "record", lambda _: record)

    async def auth() -> GitHubAuth:
        return GitHubAuth(AuthSource.ENVIRONMENT, "synthetic-fixture-credential")

    monkeypatch.setattr("forge_dashboard.services.github.resolve_auth", auth)
    await runtime.open()
    await github.project_upserted(record)
    # A policy that would allow a normal agent report still cannot approve a finding.
    await automation.update_config(
        AutomationConfig(
            repositories=(
                RepoAutomationPolicy(
                    repo="test-owner/test-project",
                    owner="test-owner",
                    enabled=True,
                    automatic_actions=("create-issue",),
                    provider_route="codex",
                ),
            )
        )
    )
    bundle = data_paths.reports / "security" / "owner-test-owner" / "repo-test-project.json"
    bundle.parent.mkdir(parents=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://127.0.0.1"
    ) as client:
        yield client, bundle, repo, sha
    await runtime.stop()


def reports(sha: str) -> dict[str, Any]:
    return {
        "repo": "test-owner/test-project",
        "sha": sha,
        "gitleaks": [{"RuleID": CANARY, "File": CANARY, "Secret": CANARY, "Match": CANARY, "StartLine": 10}],
        "osv": {
            "results": [
                {
                    "source": {"path": CANARY},
                    "packages": [
                        {
                            "package": {"ecosystem": "PyPI", "name": CANARY, "version": "1.0.0"},
                            "groups": [{"ids": ["DEMO-2", "DEMO-1"]}],
                            "vulnerabilities": [{"id": "DEMO-1", "details": CANARY}],
                        }
                    ],
                }
            ]
        },
        "semgrep": {
            "results": [
                {
                    "check_id": CANARY,
                    "path": CANARY,
                    "start": {"line": 42},
                    "extra": {"message": CANARY, "lines": CANARY, "is_ignored": False},
                }
            ],
            "errors": [],
        },
    }


def created_issue(request: httpx.Request, number: int) -> httpx.Response:
    payload = json.loads(request.content)
    stamp = datetime.now(UTC).isoformat()
    return httpx.Response(
        201,
        json={
            **issue_json(number, payload["title"], body=payload["body"]),
            "html_url": f"{ORIGIN}/issues/{number}",
            "url": f"{ISSUES}/{number}",
            "repository_url": ISSUES.removesuffix("/issues"),
            "created_at": stamp,
            "updated_at": stamp,
        },
    )


async def test_imports_three_redacted_findings_and_dedupes_rescans(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
    data_paths: DataPaths,
    git: Git,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, bundle, repo, sha = security_app
    scan = reports(sha)
    scan["gitleaks"][0]["File"] = "fixture.txt"
    advisory = scan["osv"]["results"][0]["packages"][0]["groups"][0]
    advisory["ids"] = ["DEMO-3", "DEMO-2"]
    bundle.write_text(json.dumps(scan))
    with respx.mock(assert_all_called=False) as github, caplog.at_level(logging.INFO):
        imported = await client.post(f"{API}/import-reports", json=PROJECT)
        assert imported.status_code == 200
        first = await client.post(f"{API}/findings", json=PROJECT)
        findings = first.json()["findings"]
        assert {finding["kind"] for finding in findings} == {"secret", "dependency", "static-analysis"}
        assert len(findings) == 3
        scan["gitleaks"][0]["StartLine"] += 1
        scan["gitleaks"][0]["File"] = str(repo / "fixture.txt")
        scan["semgrep"]["results"][0]["start"]["line"] += 1
        git(repo, "commit", "--allow-empty", "-m", "Rescan another commit")
        scan["sha"] = git(repo, "rev-parse", "HEAD")
        advisory["ids"] = ["DEMO-1", "DEMO-2", "DEMO-3"]
        scan["osv"]["results"].append(scan["osv"]["results"][0])
        bundle.write_text(json.dumps(scan))
        assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
        repeated = await client.post(f"{API}/findings", json=PROJECT)
        assert repeated.json() == first.json()
        advisory["ids"] = ["DEMO-1"]
        bundle.write_text(json.dumps(scan))
        assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
        assert (await client.post(f"{API}/findings", json=PROJECT)).json() == first.json()
        assert not github.calls

    assert CANARY not in first.text + imported.text + caplog.text
    assert CANARY.encode() not in data_paths.database.read_bytes()
    assert CANARY.encode() not in data_paths.database.with_suffix(".sqlite3-wal").read_bytes()
    assert not list(data_paths.jobs.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="POSIX paths can contain a literal backslash")
async def test_distinct_posix_files_do_not_share_a_finding(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
) -> None:
    client, bundle, _, sha = security_app
    scan = reports(sha)
    scan["gitleaks"] = [{**scan["gitleaks"][0], "File": path} for path in ("sample/file.txt", r"sample\file.txt")]
    bundle.write_text(json.dumps(scan))
    assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
    findings = (await client.post(f"{API}/findings", json=PROJECT)).json()["findings"]
    assert sum(finding["kind"] == "secret" for finding in findings) == 2


@pytest.mark.parametrize("spelling", ["parent segment", "symlink", "double slash"])
def test_checkout_spelling_does_not_change_the_file_fingerprint(tmp_path: Path, spelling: str) -> None:
    canonical = tmp_path / "repo"
    canonical.mkdir()
    if spelling == "symlink":
        checkout = tmp_path / "alias"
        try:
            checkout.symlink_to(canonical, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable")
    elif spelling == "double slash":
        if os.name != "posix":
            pytest.skip("double leading slash on POSIX")
        checkout = Path(f"/{canonical}")
    else:
        checkout = tmp_path / "nested" / ".." / "repo"
    scan = reports("a" * 40)
    bundle = tmp_path / "reports" / "security" / "owner-test-owner" / "repo-test-project.json"
    bundle.parent.mkdir(parents=True)
    scan["gitleaks"][0]["File"] = "fixture.txt"
    bundle.write_text(json.dumps(scan))
    _, relative = _redacted_bundle(tmp_path, "test-owner/test-project", checkout, b"synthetic-key")
    scan["gitleaks"][0]["File"] = str(canonical / "fixture.txt")
    bundle.write_text(json.dumps(scan))
    _, absolute = _redacted_bundle(tmp_path, "test-owner/test-project", checkout, b"synthetic-key")
    assert absolute == relative


async def test_distinct_advisories_for_one_package_remain_separate(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
) -> None:
    client, bundle, _, sha = security_app
    scan = reports(sha)
    groups = scan["osv"]["results"][0]["packages"][0]["groups"]
    groups.append({"ids": ["DEMO-3"], "aliases": ["ALIAS-3"]})
    bundle.write_text(json.dumps(scan))
    assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
    findings = (await client.post(f"{API}/findings", json=PROJECT)).json()["findings"]
    assert sum(finding["kind"] == "dependency" for finding in findings) == 2


async def test_linked_advisories_in_separate_sources_keep_the_published_finding(
    security_app: tuple[httpx.AsyncClient, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fixed_key(_service: SecurityFindingsService) -> bytes:
        return b"a" * 32

    monkeypatch.setattr(SecurityFindingsService, "_fingerprint_key", fixed_key)
    client, bundle, _, sha = security_app
    scan = reports(sha)
    scan["gitleaks"] = []
    scan["semgrep"]["results"] = []
    source = scan["osv"]["results"][0]
    package = source["packages"][0]
    package["groups"] = [{"ids": ["DEMO-2"]}]
    bundle.write_text(json.dumps(scan))
    with respx.mock(assert_all_called=False) as github:
        github.get("https://api.github.com/user").respond(200, json={"id": 123})
        create = github.post(ISSUES).mock(side_effect=lambda request: created_issue(request, 41))
        assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
        [finding] = (await client.post(f"{API}/findings", json=PROJECT)).json()["findings"]
        approved = await client.post(
            f"{API}/approve-and-publish",
            json={**PROJECT, "finding_id": finding["id"], "approval": finding["approval"]},
        )
        assert approved.json() == {"issue_number": 41}
        before = (await client.post(f"{API}/findings", json=PROJECT)).json()

        package["groups"] = [{"ids": ["DEMO-2"], "aliases": ["DEMO-3"]}]
        source_with_alias = {**source, "packages": [{**package, "groups": [{"ids": ["DEMO-3"]}]}]}
        linked_source = {**source, "packages": [{**package, "groups": [{"ids": ["DEMO-3", "DEMO-1"]}]}]}
        scan["osv"]["results"] = [source_with_alias, source, linked_source]
        bundle.write_text(json.dumps(scan))
        assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
        assert (await client.post(f"{API}/findings", json=PROJECT)).json() == before
        assert create.call_count == 1


async def test_publication_requires_approval_and_only_posts_redacted_issue(
    security_app: tuple[httpx.AsyncClient, Path, Path, str], data_paths: DataPaths
) -> None:
    client, bundle, _, sha = security_app
    bundle.write_text(json.dumps(reports(sha)))
    with respx.mock(assert_all_called=False) as github:
        create = github.post(ISSUES).mock(side_effect=lambda request: created_issue(request, 41))
        github.get("https://api.github.com/user").respond(200, json={"id": 123})
        assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
        found = await client.post(f"{API}/findings", json=PROJECT)
        finding = next(item for item in found.json()["findings"] if item["kind"] == "secret")
        approve = {**PROJECT, "finding_id": finding["id"], "approval": finding["approval"]}
        assert not github.calls

        stale = await client.post(f"{API}/approve-and-publish", json={**approve, "approval": "0" * 64})
        assert stale.status_code == 409
        with write_scope(None, automatic=True):
            denied = await client.post(f"{API}/approve-and-publish", json=approve)
        assert denied.status_code == 403
        assert not github.calls

        published = await client.post(f"{API}/approve-and-publish", json=approve)
        assert published.status_code == 200
        assert published.json() == {"issue_number": 41}
        recorded = await client.post(f"{API}/findings", json=PROJECT)
        assert next(item for item in recorded.json()["findings"] if item["id"] == finding["id"])["issue_number"] == 41
        assert (await client.post(f"{API}/approve-and-publish", json=approve)).json() == published.json()
        assert create.call_count == 1
        payload = json.loads(create.calls.last.request.content)
        assert payload["title"] == finding["summary"]["title"]
        assert finding["summary"]["body"] in payload["body"]
        assert CANARY not in json.dumps(payload) + recorded.text + denied.text + published.text
    assert CANARY.encode() not in data_paths.database.with_suffix(".sqlite3-wal").read_bytes()


async def test_different_findings_with_the_same_redacted_title_get_distinct_receipts(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
) -> None:
    client, bundle, _, sha = security_app
    scan = reports(sha)
    scan["gitleaks"].append({**scan["gitleaks"][0], "File": f"other/{CANARY}"})
    bundle.write_text(json.dumps(scan))
    assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
    found = await client.post(f"{API}/findings", json=PROJECT)
    first, second = (finding for finding in found.json()["findings"] if finding["kind"] == "secret")
    assert first["summary"] == second["summary"]
    with respx.mock(assert_all_called=False) as github:
        github.get("https://api.github.com/user").respond(200, json={"id": 123})
        ids = iter((41, 42))
        create = github.post(ISSUES).mock(side_effect=lambda request: created_issue(request, next(ids)))
        for finding, expected in ((first, 41), (second, 42)):
            published = await client.post(
                f"{API}/approve-and-publish",
                json={**PROJECT, "finding_id": finding["id"], "approval": finding["approval"]},
            )
            assert published.json() == {"issue_number": expected}
        assert create.call_count == 2


async def test_malformed_report_does_not_echo_its_contents_or_import_partial_findings(
    security_app: tuple[httpx.AsyncClient, Path, Path, str], caplog: pytest.LogCaptureFixture
) -> None:
    client, bundle, _, sha = security_app
    scan = reports(sha)
    scan["semgrep"]["results"] = CANARY
    bundle.write_text(json.dumps(scan))
    with respx.mock(assert_all_called=False) as github:
        bad = await client.post(f"{API}/import-reports", json=PROJECT)
        assert bad.status_code == 422
        assert CANARY not in bad.text + caplog.text
        found = await client.post(f"{API}/findings", json=PROJECT)
        assert found.json()["findings"] == []
        assert not github.calls


async def test_import_action_omits_invalid_request_body_from_diagnostic(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
    data_paths: DataPaths,
) -> None:
    client, _, _, sha = security_app
    invalid = await client.post(f"{API}/import-reports", json=reports(sha))
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid action input"}
    with pytest.raises(ActionError, match=r"^Invalid action input$"):
        await build_runtime(data_paths).invoke("security-findings", "import-reports", {"bundle": CANARY})


async def test_unknown_project_is_not_echoed_by_any_findings_action(data_paths: DataPaths) -> None:
    runtime = build_runtime(data_paths)
    transport = httpx.ASGITransport(app=create_app(runtime))
    requests = {
        "findings": {},
        "import-reports": {},
        "approve-and-publish": {"finding_id": "a" * 32, "approval": "b" * 64},
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        for action, fields in requests.items():
            for unknown in (CANARY, "another-synthetic-project"):
                body: dict[str, JsonValue] = {**fields, "project_id": unknown}
                response = await client.post(f"{API}/{action}", json=body)
                assert response.status_code == 404
                assert response.json() == {"detail": "Project unavailable"}
                with pytest.raises(ActionError, match=r"^Project unavailable$") as unavailable:
                    await runtime.invoke("security-findings", action, body)
                assert unavailable.value.status == 404


@pytest.mark.parametrize(
    ("problem", "status"),
    [
        ("different repository", 409),
        ("unavailable commit", 409),
        ("scanner error", 422),
        ("missing path", 422),
        ("oversized", 422),
        ("non-regular file", 404),
        ("symlink", 422),
    ],
)
async def test_failed_import_leaves_the_existing_findings_intact(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
    data_paths: DataPaths,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    problem: str,
    status: int,
) -> None:
    client, bundle, _, sha = security_app
    scan = reports(sha)
    bundle.write_text(json.dumps(scan))
    assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
    before = (await client.post(f"{API}/findings", json=PROJECT)).json()

    match problem:
        case "different repository":
            scan["repo"] = "different/repository"
        case "unavailable commit":
            scan["sha"] = "a" * 40
        case "scanner error":
            scan["semgrep"]["errors"] = [{"message": CANARY}]
        case "missing path":
            scan["gitleaks"][0]["File"] = ""
        case "oversized":
            monkeypatch.setattr("forge_dashboard.services.security_findings.MAX_REPORT_BYTES", 100)
    bundle.write_text(json.dumps(scan))

    if problem == "non-regular file":
        bundle.unlink()
        bundle.mkdir()
    elif problem == "symlink":
        other = bundle.with_name("other.json")
        bundle.rename(other)
        try:
            bundle.symlink_to(other)
        except OSError:
            pytest.skip("symlinks are unavailable")

    rejected = await client.post(f"{API}/import-reports", json=PROJECT)
    assert rejected.status_code == status
    assert (await client.post(f"{API}/findings", json=PROJECT)).json() == before
    state = await client.get("/api/services/security-findings/state")
    assert state.json()["state"] == {}
    assert CANARY not in rejected.text + state.text + caplog.text
    assert CANARY.encode() not in data_paths.database.with_suffix(".sqlite3-wal").read_bytes()


async def test_publish_rechecks_origin_at_dispatch(
    security_app: tuple[httpx.AsyncClient, Path, Path, str], git: Git, data_paths: DataPaths
) -> None:
    client, bundle, repo, sha = security_app
    bundle.write_text(json.dumps(reports(sha)))
    assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
    found = await client.post(f"{API}/findings", json=PROJECT)
    finding = found.json()["findings"][0]
    approve = {**PROJECT, "finding_id": finding["id"], "approval": finding["approval"]}

    def changed_origin(_request: httpx.Request) -> httpx.Response:
        git(repo, "remote", "set-url", "origin", "https://github.com/test-owner/different")
        return httpx.Response(200, json={"id": 123})

    with respx.mock(assert_all_called=False) as github:
        create = github.post(ISSUES).respond(201, json=issue_json(41, "Redacted"))
        github.get("https://api.github.com/user").mock(side_effect=changed_origin)
        rejected = await client.post(f"{API}/approve-and-publish", json=approve)
        assert rejected.status_code == 409
        assert not create.called
        assert (await client.post(f"{API}/findings", json=PROJECT)).json()["findings"] == []
    assert CANARY not in rejected.text
    assert CANARY.encode() not in data_paths.database.with_suffix(".sqlite3-wal").read_bytes()


async def test_publish_failure_returns_fixed_diagnostic(
    security_app: tuple[httpx.AsyncClient, Path, Path, str],
    data_paths: DataPaths,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, bundle, _, sha = security_app
    bundle.write_text(json.dumps(reports(sha)))
    assert (await client.post(f"{API}/import-reports", json=PROJECT)).status_code == 200
    found = await client.post(f"{API}/findings", json=PROJECT)
    finding = found.json()["findings"][0]
    with respx.mock(assert_all_called=False) as github:
        github.get("https://api.github.com/user").respond(200, json={"id": 123})
        create = github.post(ISSUES).respond(422, json={"message": CANARY})
        rejected = await client.post(
            f"{API}/approve-and-publish",
            json={**PROJECT, "finding_id": finding["id"], "approval": finding["approval"]},
        )
        assert rejected.status_code == 422
        assert create.call_count == 1
        assert CANARY not in rejected.text + caplog.text + create.calls.last.request.content.decode()
        assert (await client.post(f"{API}/findings", json=PROJECT)).json() == found.json()
    assert CANARY.encode() not in data_paths.database.with_suffix(".sqlite3-wal").read_bytes()
