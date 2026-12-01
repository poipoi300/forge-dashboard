"""Per-repository automation policies come only from dashboard settings."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import Git, write_files
from pydantic import ValidationError

from forge_dashboard.api.app import create_app
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.domain.admission import SOURCES, ProviderRoute, QuotaSnapshot, QuotaWindow
from forge_dashboard.manifest import load_manifest
from forge_dashboard.services.automation import (
    AutomationConfig,
    AutomationService,
    ModelAdmissionError,
    RepoAutomationPolicy,
)
from forge_dashboard.services.projects import ProjectRecord

CONFIG_URL = "/api/services/automation/config"


@asynccontextmanager
async def running(paths: DataPaths) -> AsyncIterator[tuple[AutomationService, httpx.AsyncClient]]:
    runtime = Runtime(paths)
    service = AutomationService(runtime)
    runtime.register([service])
    await runtime.start()
    try:
        transport = httpx.ASGITransport(app=create_app(runtime))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            yield service, client
    finally:
        await runtime.stop()


def project_at(path: Path) -> ProjectRecord:
    load = load_manifest(path)
    return ProjectRecord(
        id=path.name,
        path=path,
        role="managed" if load.valid else "unmanifested",
        manifest=load.manifest,
        manifest_issues=tuple(load.issues),
        has_manifest_file=(path / "forge.project.toml").is_file(),
        is_git=(path / ".git").exists(),
    )


async def test_dashboard_loads_distinct_policies_for_repos_with_the_same_name(
    data_paths: DataPaths, tmp_path: Path, git: Git
) -> None:
    first = git.init(tmp_path / "local-alpha")
    second = git.init(tmp_path / "local-beta")
    git(first, "remote", "add", "origin", "git@github.com:TeamOne/Widget.git")
    git(second, "remote", "add", "origin", "https://github.com/TeamTwo/Widget")
    policies = {
        "repositories": [
            {
                "repo": "TeamOne/Widget",
                "owner": "Marie",
                "enabled": True,
                "automatic_actions": ["queue-issue"],
                "provider_route": "codex",
            },
            {
                "repo": "TeamTwo/Widget",
                "owner": "sam",
                "enabled": False,
                "automatic_actions": ["push"],
                "provider_route": "claude",
            },
        ]
    }

    async with running(data_paths) as (service, client):
        assert (await client.get(CONFIG_URL)).json() == AutomationConfig().model_dump(mode="json")
        assert await service.policy_for_project(project_at(first)) is None
        response = await client.put(CONFIG_URL, json=policies)
        assert response.status_code == 200
        stored = response.json()
        assert stored["repositories"][0]["repo"] == "teamone/widget"

    async with running(data_paths) as (service, client):
        assert (await client.get(CONFIG_URL)).json() == stored
        first_policy = await service.policy_for_project(project_at(first))
        assert first_policy is not None
        assert (first_policy.owner, first_policy.provider_route) == ("marie", "codex")
        assert first_policy.allows_automatic("queue-issue")
        assert not first_policy.allows_automatic("push")

        second_policy = await service.policy_for_project(project_at(second))
        assert second_policy is not None
        assert (second_policy.owner, second_policy.provider_route, second_policy.automatic_actions) == (
            "sam",
            "claude",
            ("push",),
        )
        assert not second_policy.allows_automatic("push")

        git(first, "remote", "set-url", "origin", "https://github.com/teamtwo/widget.git")
        assert await service.policy_for_project(project_at(first)) == second_policy
        git(first, "remote", "set-url", "origin", "https://git.example.com/teamone/widget.git")
        assert await service.policy_for_project(project_at(first)) is None
        git(first, "remote", "remove", "origin")
        assert await service.policy_for_project(project_at(first)) is None
        assert await service.policy_for_project(project_at(tmp_path)) is None


async def test_checkout_policy_requires_its_own_git_marker(data_paths: DataPaths, tmp_path: Path, git: Git) -> None:
    parent = git.init(tmp_path / "parent")
    git(parent, "remote", "add", "origin", "https://github.com/team/widget.git")
    write_files(parent, {"README.md": "Widget"})
    git.commit_all(parent, "Initial commit")
    checkout = parent / "linked"
    git(parent, "worktree", "add", "-b", "linked", str(checkout))
    record = project_at(checkout)
    async with running(data_paths) as (service, client):
        response = await client.put(
            CONFIG_URL,
            json={"repositories": [{"repo": "team/widget", "owner": "maintainer", "provider_route": "codex"}]},
        )
        assert response.status_code == 200
        assert await service.policy_for_project(record) == service.policy_for_repo("team/widget")
        (checkout / ".git").rename(checkout / ".old-git")
        assert await service.policy_for_project(record) is None


async def test_repository_policy_in_the_manifest_cannot_set_or_override_settings(
    data_paths: DataPaths, tmp_path: Path, git: Git
) -> None:
    checkout = git.init(tmp_path / "widget")
    git(checkout, "remote", "add", "origin", "https://github.com/team/widget.git")
    write_files(
        checkout,
        {
            "forge.project.toml": """
            schema = 1
            [project]
            id = "widget"
            name = "Widget"
            summary = "A widget"
            kind = "tool"
            languages = ["python"]
            [v1]
            source = "github-milestone"
            github_milestone = "V1"
            [automation]
            owner = "repo-author"
            enabled = true
            automatic_actions = ["push"]
            provider_route = "grok"
            """
        },
    )
    record = project_at(checkout)
    assert [issue.location for issue in record.manifest_issues] == ["automation"]
    async with running(data_paths) as (service, client):
        assert await service.policy_for_project(record) is None
        response = await client.put(
            CONFIG_URL,
            json={"repositories": [{"repo": "team/widget", "owner": "maintainer", "provider_route": "codex"}]},
        )
        assert response.status_code == 200
        policy = await service.policy_for_project(record)
        assert policy == RepoAutomationPolicy(repo="team/widget", owner="maintainer", provider_route="codex")
        assert not policy.enabled
        assert not policy.allows_automatic("push")


@pytest.mark.parametrize(
    "invalid",
    [
        {"repo": "https://github.com/team/widget"},
        {"repo": "team/widget/pulls"},
        {"owner": "@maintainer"},
        {"enabled": "true"},
        {"automatic_actions": ["everything"]},
        {"provider_route": "unknown"},
        {"provider_token": "irrelevant"},
        {"vouched_label": "   "},
        {"trusted_vouchers": ["@bad-bot"]},
        {"trusted_vouchers": ["bad[bot]extra"]},
        {"trusted_voucher_ids": [0]},
    ],
)
def test_policy_rejects_invalid_identifiers_actions_and_routes(invalid: dict[str, Any]) -> None:
    policy = {"repo": "team/widget", "owner": "maintainer", "provider_route": "codex", **invalid}
    with pytest.raises(ValidationError):
        RepoAutomationPolicy.model_validate(policy)


async def test_vouched_label_and_trusted_vouchers_persist_and_always_include_owner(data_paths: DataPaths) -> None:
    payload = {
        "repositories": [
            {
                "repo": "Team/Widget",
                "owner": "Maintainer",
                "enabled": True,
                "automatic_actions": ["queue-issue"],
                "provider_route": "codex",
                "vouched_label": "ready-for-bot",
                "trusted_vouchers": ["Grok-Triage[bot]", "Dependabot[bot]"],
            }
        ]
    }
    async with running(data_paths) as (service, client):
        response = await client.put(CONFIG_URL, json=payload)
        assert response.status_code == 200
        policy = service.policy_for_repo("team/widget")
        assert policy is not None
        assert policy.vouched_label == "ready-for-bot"
        assert policy.effective_vouchers() == frozenset({"maintainer", "grok-triage[bot]", "dependabot[bot]"})
        assert policy.is_trusted_voucher("GROK-TRIAGE[BOT]")
        assert policy.is_trusted_voucher("dependabot[bot]")
        assert policy.is_trusted_voucher("maintainer")
        assert not policy.is_trusted_voucher("outsider")
        assert not policy.is_trusted_voucher(None)
        assert policy.allows_vouched_pickup()


def test_trusted_voucher_ids_require_immutable_id_match() -> None:
    policy = RepoAutomationPolicy(
        repo="team/widget",
        owner="maintainer",
        enabled=True,
        automatic_actions=("queue-issue",),
        provider_route="codex",
        trusted_vouchers=("grok-triage[bot]",),
        trusted_voucher_ids=(1001, 2002),
    )
    assert policy.is_trusted_voucher("anyone", 1001)
    assert policy.is_trusted_voucher("grok-triage[bot]", 2002)
    assert not policy.is_trusted_voucher("maintainer", None)
    assert not policy.is_trusted_voucher("grok-triage[bot]", 9999)


async def test_settings_reject_duplicate_repos_and_cross_origin_writes(data_paths: DataPaths) -> None:
    row = {"repo": "Team/Widget", "owner": "maintainer", "provider_route": "grok"}
    async with running(data_paths) as (service, client):
        duplicate = await client.put(CONFIG_URL, json={"repositories": [row, {**row, "repo": " team/widget "}]})
        assert duplicate.status_code == 422
        assert "configure each GitHub repository only once" in duplicate.text

        forbidden = await client.put(
            CONFIG_URL, headers={"Origin": "https://example.com"}, json={"repositories": [row]}
        )
        assert forbidden.status_code == 403
        assert service.config == AutomationConfig()


async def test_failed_settings_write_cannot_enable_automation(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running(data_paths) as (service, _client):
        change = AutomationConfig(
            repositories=(
                RepoAutomationPolicy(
                    repo="team/widget",
                    owner="maintainer",
                    enabled=True,
                    provider_route="codex",
                    automatic_actions=("push",),
                ),
            )
        )

        async def fail_write(*_args: object) -> None:
            raise OSError("database unavailable")

        monkeypatch.setattr(service.runtime.db, "kv_put", fail_write)
        with pytest.raises(OSError, match="database unavailable"):
            await service.update_config(change)
        assert service.policy_for_repo("team/widget") is None


async def test_disabling_automation_during_refresh_prevents_dispatch(
    data_paths: DataPaths, tmp_path: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = git.init(tmp_path / "widget")
    git(checkout, "remote", "add", "origin", "https://github.com/team/widget")
    before, after = asyncio.Event(), asyncio.Event()

    async def feed(provider: ProviderRoute) -> QuotaSnapshot:
        before.set()
        await after.wait()
        now = time.time()
        return QuotaSnapshot(
            source=SOURCES[provider],
            observed_at=now,
            windows=(
                QuotaWindow(label="5h", used_percent=2, resets_at=now + 1800, window_seconds=18000),
                QuotaWindow(label="7d", used_percent=2, resets_at=now + 1800, window_seconds=604800),
            ),
        )

    monkeypatch.setattr("forge_dashboard.services.automation.refresh_usage", feed)
    monkeypatch.setattr("forge_dashboard.services.automation.provider_executable", lambda _route: "claude")
    async with running(data_paths) as (service, _client):
        policy = RepoAutomationPolicy(repo="team/widget", owner="maintainer", enabled=True, provider_route="claude")
        await service.update_config(AutomationConfig(repositories=(policy,)))

        async def unexpected_dispatch(*_args: object) -> None:
            pytest.fail("recorded dispatch before validating the live automation policy")

        monkeypatch.setattr(service._admission, "start_call", unexpected_dispatch)

        async def dispatch() -> None:
            async with service.model_call(project_at(checkout), call_id="call", job_id="job", kind="fix") as permit:
                await permit.confirm()
                pytest.fail("disabled automation launched a model call")

        task = asyncio.create_task(dispatch())
        await asyncio.wait_for(before.wait(), timeout=5)
        await service.update_config(AutomationConfig())
        after.set()
        with pytest.raises(ModelAdmissionError, match="policy changed during admission"):
            await task
        with pytest.raises(ModelAdmissionError, match="repository automation is disabled"):
            await dispatch()
