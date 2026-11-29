"""Adapts the GitHub service to what other services ask of GitHub, so they never import it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from forge_dashboard.github.models import CreatePullRequestInput, GitHubPull, GitHubRepoInfo


class GitHubCalls(Protocol):
    """The part of `GitHubService` the bridge uses."""

    async def open_pull_request_for_branch(
        self,
        request: CreatePullRequestInput,
        *,
        expected_repo: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> GitHubPull: ...

    def repo_info(self, project_id: str) -> GitHubRepoInfo | None: ...


class GitHubBridge:
    """Implements the agents service's `PullRequestOpener` and the forks parent lookup."""

    def __init__(self, github: GitHubCalls) -> None:
        self._github = github

    async def open_pull_request(
        self,
        project_id: str,
        head: str,
        base: str,
        title: str,
        body: str,
        *,
        expected_repo: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        pull = await self._github.open_pull_request_for_branch(
            CreatePullRequestInput(project_id=project_id, head=head, base=base, title=title, body=body),
            expected_repo=expected_repo,
            before_write=before_write,
        )
        return pull.html_url

    async def parent_clone_url(self, project_id: str) -> str | None:
        """The clone URL of the repository a GitHub fork was forked from."""
        info = self._github.repo_info(project_id)
        if info is None or not info.fork or info.parent is None:
            return None
        return f"https://github.com/{info.parent}.git"
