"""The bridge turns GitHub service calls into what agents and forks ask for."""

from collections.abc import Awaitable, Callable

from forge_dashboard.github.bridge import GitHubBridge
from forge_dashboard.github.models import (
    CreatePullRequestInput,
    GitHubPull,
    GitHubRepoInfo,
)


class StubGitHub:
    def __init__(self, info: GitHubRepoInfo | None) -> None:
        self.info = info
        self.created: list[CreatePullRequestInput] = []

    async def open_pull_request_for_branch(
        self,
        request: CreatePullRequestInput,
        *,
        expected_repo: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> GitHubPull:
        self.created.append(request)
        return GitHubPull(
            number=9,
            title=request.title,
            head_branch=request.head,
            base_branch=request.base or "main",
            head_sha="abc",
            created_at=0,
            updated_at=0,
            html_url="https://github.com/o/r/pull/9",
        )

    def repo_info(self, project_id: str) -> GitHubRepoInfo | None:
        return self.info


def _info(fork: bool, parent: str | None) -> GitHubRepoInfo:
    return GitHubRepoInfo(
        repo="me/r", html_url="https://github.com/me/r", default_branch="main", private=False, fork=fork, parent=parent
    )


async def test_pull_request_creation_uses_the_github_service() -> None:
    stub = StubGitHub(None)
    bridge = GitHubBridge(stub)
    url = await bridge.open_pull_request("p", "topic", "main", "Title", "Body")
    assert url == "https://github.com/o/r/pull/9"
    assert (stub.created[0].head, stub.created[0].base, stub.created[0].body) == ("topic", "main", "Body")


async def test_parent_clone_urls_only_for_github_forks() -> None:
    assert await GitHubBridge(StubGitHub(None)).parent_clone_url("p") is None
    assert await GitHubBridge(StubGitHub(_info(False, None))).parent_clone_url("p") is None
    fork = GitHubBridge(StubGitHub(_info(True, "octocat/Hello-World")))
    assert await fork.parent_clone_url("p") == "https://github.com/octocat/Hello-World.git"
