"""Read one repository's data through the client.

`take_snapshot` gathers what the overview needs and is what the poll loop
runs; the other functions back the on-demand queries. Requests run one after
another: they are conditional and mostly answered with a 304, and sequential
reads keep the rate-limit gate and failures easy to reason about.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal
from urllib.parse import quote

from pydantic import AwareDatetime, BaseModel, ConfigDict, JsonValue

from forge_dashboard.domain.vouch import ContentEdit, PullReview, TimelineEvent, VouchComment, VouchSubject
from forge_dashboard.github.client import (
    GitHubClient,
    GitHubError,
    NotFoundError,
    RateLimitedError,
    validate_list,
    validate_payload,
)
from forge_dashboard.github.facts import (
    ChecksState,
    checks_from_check_runs,
    checks_from_rollup,
    combine_checks,
    count_open_issues,
    newest_run_per_workflow,
)
from forge_dashboard.github.models import GitHubPull
from forge_dashboard.github.payloads import (
    CheckRunsPayload,
    CombinedStatusPayload,
    CommitSha,
    IssuePayload,
    MilestonePayload,
    PullPayload,
    PullQueryPayload,
    PullReviewComparePayload,
    PullReviewDetailPayload,
    RepoPayload,
    ReviewBranchTipPayload,
    ReviewFilePayload,
    ReviewTreePayload,
    RunPayload,
    RunsPayload,
    VouchSubjectQueryPayload,
    VouchTimelineNodePayload,
    WorkflowPayload,
    WorkflowsPayload,
)

PullState = Literal["open", "closed", "all"]

REVIEW_DIFF_BYTES = 48_000
_REVIEW_RESPONSE_BYTES = 768_000
_REVIEW_MAX_FILES = 50  # Below both the PR files page size and GitHub's 300-file compare ceiling.
_OUTSIDE_ASSOCIATIONS = frozenset({"NONE", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "CONTRIBUTOR"})
_HUNK_HEADER = re.compile(r"^@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@(?: |$)")
_DIFF_MEDIA_TYPE = "application/vnd.github.diff"
_MODE_CHANGE = re.compile(r"old mode ([0-7]{6})\nnew mode (?!\1)[0-7]{6}")
_EMPTY_FILE_CHANGE = re.compile(r"(new|deleted) file mode [0-7]{6}\nindex ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})")
_EMPTY_BLOB_SHA = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
_GIT_PATH_ESCAPES = {7: r"\a", 8: r"\b", 9: r"\t", 10: r"\n", 11: r"\v", 12: r"\f", 13: r"\r", 34: r"\"", 92: r"\\"}


class PullReviewUnavailable(GitHubError):
    """GitHub did not provide an eligible pull request or an exact complete diff."""


class PullReviewRevision(BaseModel):
    """The repository and exact commits to which an outside review applies."""

    model_config = ConfigDict(frozen=True)

    repo: str
    repo_id: int
    number: int
    base_sha: CommitSha
    head_sha: CommitSha


@dataclass(frozen=True)
class OutsidePull:
    revision: PullReviewRevision
    detail: PullReviewDetailPayload


async def _review_detail(client: GitHubClient, path: str) -> PullReviewDetailPayload:
    payload = await client.get_bounded_json(path, max_bytes=_REVIEW_RESPONSE_BYTES, essential=True)
    return validate_payload(path, PullReviewDetailPayload, payload)


async def fetch_outside_pull(client: GitHubClient, slug: str, number: int) -> OutsidePull:
    """Read an eligible fork PR and verify the current tip of its target branch."""
    path = f"/repos/{slug}/pulls/{number}"
    detail = await _review_detail(client, path)
    base_repo, head_repo = detail.base.repo, detail.head.repo
    if detail.number != number or base_repo is None or base_repo.full_name.lower() != slug:
        raise PullReviewUnavailable("GitHub did not return the requested repository and pull request")
    if (
        detail.state != "open"
        or detail.user is None
        or detail.author_association not in _OUTSIDE_ASSOCIATIONS
        or head_repo is None
        or head_repo.id == base_repo.id
    ):
        raise PullReviewUnavailable("Review requires an open pull request from an outside contributor's fork")
    ref_path = f"/repos/{slug}/git/ref/heads/{quote(detail.base.ref, safe='/')}"
    tip = validate_payload(
        ref_path,
        ReviewBranchTipPayload,
        await client.get_bounded_json(ref_path, max_bytes=_REVIEW_RESPONSE_BYTES, essential=True),
    )
    if tip.ref != f"refs/heads/{detail.base.ref}" or tip.object.sha != detail.base.sha:
        raise PullReviewUnavailable("Pull request base does not match its live target branch")
    if await _review_detail(client, path) != detail:
        raise PullReviewUnavailable("Pull request changed while checking its live target branch")
    revision = PullReviewRevision(
        repo=slug, repo_id=base_repo.id, number=number, base_sha=tip.object.sha, head_sha=detail.head.sha
    )
    return OutsidePull(revision, detail)


def _complete_patch(file: ReviewFilePayload) -> bool:
    """Account for every changed line and every old/new line declared by each hunk."""
    if file.status in ("renamed", "copied") and not file.previous_filename:
        return False
    if not file.unified_diff:
        return file.additions == file.deletions == 0
    old = new = additions = deletions = 0
    old_end = new_end = 0
    in_hunk = False
    after_content = False
    for line in file.unified_diff.removesuffix("\n").split("\n"):
        header = _HUNK_HEADER.match(line)
        if header is not None:
            if old or new:
                return False
            old_start, old_count, new_start, new_count = header.groups()
            old, new = int(old_count or "1"), int(new_count or "1")
            old_offset, new_offset = int(old_start) - bool(old), int(new_start) - bool(new)
            if old_offset < old_end or new_offset < new_end or not (old or new):
                return False
            old_end, new_end = old_offset + old, new_offset + new
            in_hunk = True
            after_content = False
        elif after_content and line == r"\ No newline at end of file":
            after_content = False
        elif in_hunk and line.startswith((" ", "+", "-")):
            old -= line[0] != "+"
            new -= line[0] != "-"
            additions += line[0] == "+"
            deletions += line[0] == "-"
            if old < 0 or new < 0:
                return False
            after_content = True
        else:
            return False
    return in_hunk and old == new == 0 and (additions, deletions) == (file.additions, file.deletions)


def _diff_names(name: str) -> tuple[str, str]:
    """The literal and Git-quoted spellings of a path in a patch header."""
    escaped = "".join(
        _GIT_PATH_ESCAPES.get(byte, chr(byte) if 32 <= byte < 127 else f"\\{byte:03o}") for byte in name.encode()
    )
    return name, f'"{escaped}"'


def _matches_diff_block(block: str, file: ReviewFilePayload) -> bool:
    header, _, body = block.partition("\n")
    old_name = file.previous_filename or file.filename
    headers = {
        f"{left} {right}" for left in _diff_names(f"a/{old_name}") for right in _diff_names(f"b/{file.filename}")
    }
    if header not in headers:
        return False
    if file.unified_diff:
        metadata, _, hunk = body.partition("\n@@ ")
        lines = metadata.split("\n")
        old_paths = ("/dev/null",) if file.status == "added" else _diff_names(f"a/{old_name}")
        new_paths = ("/dev/null",) if file.status == "removed" else _diff_names(f"b/{file.filename}")
        return (
            len(lines) >= 2
            and any(lines[-2].removesuffix("\t") == f"--- {path}" for path in old_paths)
            and any(lines[-1].removesuffix("\t") == f"+++ {path}" for path in new_paths)
            and "@@ " + hunk.removesuffix("\n") == file.unified_diff.removesuffix("\n")
        )
    if file.status in ("renamed", "copied"):
        verb = "rename" if file.status == "renamed" else "copy"
        mode = _MODE_CHANGE.match(body)
        if mode is not None:
            body = body[mode.end() :].removeprefix("\n")
        rename_lines = set(body.split("\n"))
        return (
            "similarity index 100%" in rename_lines
            and any(f"{verb} from {path}" in rename_lines for path in _diff_names(old_name))
            and any(f"{verb} to {path}" in rename_lines for path in _diff_names(file.filename))
            and len(rename_lines) == 3
        )
    if file.status == "modified":
        return _MODE_CHANGE.fullmatch(body) is not None
    creation = _EMPTY_FILE_CHANGE.fullmatch(body)
    if creation is None or file.sha != _EMPTY_BLOB_SHA:
        return False
    verb, old, new = creation.groups()
    empty, missing = (new, old) if file.status == "added" else (old, new)
    return (
        verb == ("new" if file.status == "added" else "deleted")
        and _EMPTY_BLOB_SHA.startswith(empty)
        and set(missing) == {"0"}
    )


def _matches_raw_diff(diff: str, files: list[ReviewFilePayload]) -> bool:
    leading, *blocks = re.split(r"(?m)^diff --git ", diff.removesuffix("\n"))
    if leading or len(blocks) != len(files):
        return False
    remaining = list(files)
    for block in blocks:
        match = next((file for file in remaining if _matches_diff_block(block.removesuffix("\n"), file)), None)
        if match is None:
            return False
        remaining.remove(match)
    return True


async def _verify_header_only_content(client: GitHubClient, slug: str, comparison: PullReviewComparePayload) -> None:
    unchanged_blobs = [
        file for file in comparison.files if not file.unified_diff and file.status in ("modified", "renamed", "copied")
    ]
    if not unchanged_blobs:
        return
    commit = comparison.merge_base_commit.commit
    if commit is None:
        raise PullReviewUnavailable("GitHub did not verify the original tree for a header-only change")
    path = f"/repos/{slug}/git/trees/{commit.tree.sha}"
    tree = validate_payload(
        path,
        ReviewTreePayload,
        await client.get_bounded_json(path, max_bytes=_REVIEW_RESPONSE_BYTES, params={"recursive": 1}, essential=True),
    )
    blobs = {item.path: item.sha for item in tree.tree if item.type == "blob"}
    if (
        tree.sha != commit.tree.sha
        or tree.truncated
        or any(blobs.get(file.previous_filename or file.filename) != file.sha for file in unchanged_blobs)
    ):
        raise PullReviewUnavailable("GitHub did not verify unchanged blob contents for a header-only change")


async def fetch_outside_pull_diff(client: GitHubClient, pull: OutsidePull) -> str:
    """Match the PR's complete textual changes against a comparison pinned to the verified commits."""
    revision, detail = pull.revision, pull.detail
    if not 0 < detail.changed_files <= _REVIEW_MAX_FILES or revision.base_sha == revision.head_sha:
        raise PullReviewUnavailable("Pull request has no changes or exceeds the review file limit")
    files_path = f"/repos/{revision.repo}/pulls/{revision.number}/files"
    files = validate_list(
        files_path,
        ReviewFilePayload,
        await client.get_bounded_json(
            files_path, max_bytes=_REVIEW_RESPONSE_BYTES, params={"per_page": _REVIEW_MAX_FILES + 1}, essential=True
        ),
    )
    compare_path = f"/repos/{revision.repo}/compare/{revision.base_sha}...{revision.head_sha}"
    comparison = validate_payload(
        compare_path,
        PullReviewComparePayload,
        await client.get_bounded_json(compare_path, max_bytes=_REVIEW_RESPONSE_BYTES, essential=True),
    )
    by_name = {file.filename: file for file in files}
    if (
        comparison.base_commit.sha != revision.base_sha
        or not comparison.commits
        or comparison.commits[-1].sha != revision.head_sha
        or len(by_name) != len(files)
        or len(files) != len(comparison.files)
        or len(files) != detail.changed_files
        or by_name != {file.filename: file for file in comparison.files}
        or sum(file.additions for file in files) != detail.additions
        or sum(file.deletions for file in files) != detail.deletions
        or any(not _complete_patch(file) for file in files)
    ):
        raise PullReviewUnavailable("GitHub could not verify the complete pull request diff at these commits")
    # Keep Git's extended headers (including file modes and rename paths) in the reviewed text.
    raw = await client.get_bounded(compare_path, max_bytes=REVIEW_DIFF_BYTES, essential=True, accept=_DIFF_MEDIA_TYPE)
    pr_diff = await client.get_bounded(
        f"/repos/{revision.repo}/pulls/{revision.number}",
        max_bytes=REVIEW_DIFF_BYTES,
        essential=True,
        accept=_DIFF_MEDIA_TYPE,
    )
    if raw != pr_diff:
        raise PullReviewUnavailable("GitHub's pull request diff differs from the pinned comparison")
    try:
        diff = raw.decode()
    except UnicodeDecodeError as error:
        raise PullReviewUnavailable("GitHub did not return a UTF-8 pull request diff") from error
    if not _matches_raw_diff(diff, files):
        raise PullReviewUnavailable("GitHub's raw diff does not contain the verified pull request patches")
    await _verify_header_only_content(client, revision.repo, comparison)
    return f"Merge base: {comparison.merge_base_commit.sha}\n\n{diff}"


# Open pull requests listed per poll, and how many REST pages are counted for the total.
PULL_SAMPLE = 30
PULL_PAGES = 3
# Pages of open issues (pull requests included) sampled for labels and the newest title.
ISSUE_SAMPLE_PAGES = 2
ISSUE_MIRROR_PAGES = 5
ISSUE_MIRROR_PAGE_SIZE = 100
_GRAPHQL_PULL_STATES: dict[PullState, list[JsonValue]] = {
    "open": ["OPEN"],
    "closed": ["CLOSED", "MERGED"],
    "all": ["OPEN", "CLOSED", "MERGED"],
}

PULLS_QUERY = """
query($owner: String!, $name: String!, $states: [PullRequestState!], $first: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: $states, first: $first, orderBy: {field: UPDATED_AT, direction: DESC}) {
      totalCount
      nodes {
        number
        title
        isDraft
        url
        createdAt
        updatedAt
        headRefName
        headRefOid
        baseRefName
        author { login }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class PullListing:
    """Pull requests, most recently updated first.

    `total` is exact over GraphQL, and counts at most `PULL_PAGES` pages over REST.
    """

    pulls: list[GitHubPull]
    total: int


@dataclass(frozen=True)
class RepoSnapshot:
    """Everything the overview shows for one repository, as of one poll."""

    repo: RepoPayload
    open_issues: int
    open_prs: int
    pulls: list[GitHubPull]
    listed_issues: list[IssuePayload]
    workflows: list[WorkflowPayload]
    latest_runs: list[RunPayload]
    milestone: MilestonePayload | None
    pending_agent_issues: frozenset[int] = frozenset()


@dataclass(frozen=True)
class IssueMirror:
    """An advisory scan of one repository, with coverage and observed drift reported separately."""

    repo: str
    issues: list[IssuePayload]
    incomplete: str | None = None
    stale: bool = False


class _MirrorIssuePayload(IssuePayload):
    created_at: AwareDatetime
    updated_at: AwareDatetime
    closed_at: AwareDatetime | None = None


async def fetch_issue_mirror(client: GitHubClient, slug: str) -> IssueMirror:
    """Read recently updated issues first, with overlapping boundaries to detect offset shifts."""
    path = f"/repos/{slug}/issues"
    seen: dict[int, IssuePayload] = {}
    seen_numbers: set[int] = set()
    conflicts: set[int] = set()
    previous: list[_MirrorIssuePayload] = []
    stale = False
    incomplete: str | None = "Issue scan reached its page limit."
    for page in range(1, ISSUE_MIRROR_PAGES + 1):
        # Offsets are (page - 1) * per_page. Shrinking each page by one
        # overlaps the previous page by page - 1 rows, inside the same request cap.
        overlap = page - 1
        size = ISSUE_MIRROR_PAGE_SIZE - overlap
        try:
            batch = await client.get_models(
                path,
                _MirrorIssuePayload,
                {"state": "all", "sort": "updated", "direction": "desc", "per_page": size, "page": page},
                essential=True,
            )
        except GitHubError as error:
            denied = 400 <= error.status < 500 and error.status != 408 and not isinstance(error, RateLimitedError)
            if page == 1 or denied:
                raise
            incomplete = f"Issue scan was interrupted on page {page}."
            break
        if overlap and previous[-overlap:] != batch[:overlap]:
            stale = True
        if any(earlier.updated_at < later.updated_at for earlier, later in pairwise(batch)):
            stale = True
        for index, item in enumerate(batch):
            if index >= overlap and item.number in seen_numbers:
                stale = True
            seen_numbers.add(item.number)
            if item.is_pull_request:
                if item.number <= 0 or item.html_url.lower() != f"https://github.com/{slug.lower()}/pull/{item.number}":
                    stale = True
                continue
            if not item.matches_link(slug, item.number):
                stale = True
                continue
            if item.number in seen:
                if seen[item.number] != item:
                    conflicts.add(item.number)
                    stale = True
            else:
                seen[item.number] = item
        if len(batch) < size:
            incomplete = None
            break
        previous = batch
    return IssueMirror(slug, [seen[number] for number in sorted(seen.keys() - conflicts)], incomplete, stale)


async def take_snapshot(
    client: GitHubClient, slug: str, *, milestone_title: str | None, pull_check_limit: int
) -> RepoSnapshot:
    """Poll one repository: metadata, pull requests with checks, issues, workflows and their newest runs.

    Raises:
        GitHubError: when any request fails; nothing partial is returned.
    """
    repo = await client.get_model(f"/repos/{slug}", RepoPayload)
    pulls = await fetch_pulls(client, slug, "open", limit=PULL_SAMPLE, check_limit=pull_check_limit)
    issues = await client.get_pages(
        f"/repos/{slug}/issues",
        IssuePayload,
        {"state": "open", "sort": "created", "direction": "desc"},
        max_pages=ISSUE_SAMPLE_PAGES,
    )
    workflows = await fetch_active_workflows(client, slug)
    latest_runs = await fetch_latest_runs(client, slug, repo.default_branch, workflows)
    milestone = await find_milestone(client, slug, milestone_title) if milestone_title is not None else None
    return RepoSnapshot(
        repo=repo,
        open_issues=count_open_issues(
            repo, issues.items, listing_complete=not issues.more_available, open_prs=pulls.total
        ),
        open_prs=pulls.total,
        pulls=pulls.pulls,
        listed_issues=issues.items,
        workflows=workflows,
        latest_runs=latest_runs,
        milestone=milestone,
    )


def pull_checks_rollup(pulls: list[GitHubPull]) -> ChecksState:
    return combine_checks(pull.checks for pull in pulls)


async def fetch_pulls(
    client: GitHubClient,
    slug: str,
    state: PullState,
    *,
    limit: int,
    check_limit: int,
    essential: bool = False,
) -> PullListing:
    """Pull requests with their check status.

    One GraphQL query covers every listed pull request when authenticated.
    Over REST each pull request costs two more requests (check runs and
    commit status), so only the first `check_limit` get a status.
    """
    if client.auth.authenticated:
        owner, name = slug.split("/", 1)
        data = await client.graphql(
            PULLS_QUERY,
            {"owner": owner, "name": name, "states": _GRAPHQL_PULL_STATES[state], "first": limit},
            PullQueryPayload,
            essential=essential,
        )
        connection = data.repository.pull_requests
        return PullListing(
            pulls=[
                GitHubPull.from_node(
                    node,
                    checks_from_rollup(
                        node.commits.nodes[0].commit.status_check_rollup if node.commits.nodes else None
                    ),
                )
                for node in connection.nodes
            ],
            total=connection.total_count,
        )
    page = await client.get_pages(
        f"/repos/{slug}/pulls",
        PullPayload,
        {"state": state, "sort": "updated", "direction": "desc"},
        max_pages=PULL_PAGES,
        essential=essential,
    )
    pulls: list[GitHubPull] = []
    for index, pull in enumerate(page.items[:limit]):
        checks = await _commit_checks(client, slug, pull.head.sha, essential) if index < check_limit else None
        pulls.append(GitHubPull.from_payload(pull, checks))
    return PullListing(pulls=pulls, total=len(page.items))


async def _commit_checks(client: GitHubClient, slug: str, sha: str, essential: bool) -> ChecksState:
    check_runs = await client.get_model(
        f"/repos/{slug}/commits/{sha}/check-runs", CheckRunsPayload, {"per_page": 100}, essential=essential
    )
    status = await client.get_model(f"/repos/{slug}/commits/{sha}/status", CombinedStatusPayload, essential=essential)
    return checks_from_check_runs(check_runs.check_runs, status)


async def fetch_active_workflows(client: GitHubClient, slug: str, *, essential: bool = False) -> list[WorkflowPayload]:
    """The repository's active workflows (the first 100; a disabled or deleted one has no say in CI health)."""
    payload = await client.get_model(
        f"/repos/{slug}/actions/workflows", WorkflowsPayload, {"per_page": 100}, essential=essential
    )
    return [workflow for workflow in payload.workflows if workflow.state == "active"]


async def fetch_latest_runs(
    client: GitHubClient, slug: str, branch: str, workflows: list[WorkflowPayload], *, essential: bool = False
) -> list[RunPayload]:
    """The newest run of each given workflow on `branch`, ordered by workflow id.

    One request lists the branch's latest 100 runs. A workflow missing from
    them (quiet for a long time) is asked for individually, but only when the
    branch has more runs than that listing held.
    """
    window: dict[str, str | int | bool] = {"branch": branch, "exclude_pull_requests": True}
    listing = await client.get_model(
        f"/repos/{slug}/actions/runs", RunsPayload, {**window, "per_page": 100}, essential=essential
    )
    wanted = {workflow.id for workflow in workflows}
    newest = newest_run_per_workflow(run for run in listing.workflow_runs if run.workflow_id in wanted)
    if listing.total_count > len(listing.workflow_runs):
        for workflow in workflows:
            if workflow.id in newest:
                continue
            own = await client.get_model(
                f"/repos/{slug}/actions/workflows/{workflow.id}/runs",
                RunsPayload,
                {**window, "per_page": 1},
                essential=essential,
            )
            newest.update(newest_run_per_workflow(own.workflow_runs))
    return sorted(newest.values(), key=lambda run: run.workflow_id)


async def find_milestone(
    client: GitHubClient, slug: str, title: str, *, essential: bool = False
) -> MilestonePayload | None:
    """The milestone titled exactly `title`, open or closed."""
    page = await client.get_pages(
        f"/repos/{slug}/milestones", MilestonePayload, {"state": "all"}, max_pages=2, essential=essential
    )
    return next((milestone for milestone in page.items if milestone.title == title), None)


_ACTOR_FIELDS = """
  __typename
  login
  ... on User { databaseId }
  ... on Bot { databaseId }
"""

_COMMON_TIMELINE_FRAGMENTS = f"""
      __typename
      ... on LabeledEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} label {{ name }} }}
      ... on UnlabeledEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} label {{ name }} }}
      ... on RenamedTitleEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} }}
"""

_COMMON_VOUCH_FIELDS = f"""
  id
  lastEditedAt
  number
  state
  title
  body
  url
  createdAt
  updatedAt
  author {{ {_ACTOR_FIELDS} }}
  labels(first: 100) {{
    pageInfo {{ hasNextPage }}
    nodes {{ name }}
  }}
  userContentEdits(first: 50) {{
    totalCount
    pageInfo {{ hasNextPage }}
    nodes {{
      id
      editedAt
      editor {{ {_ACTOR_FIELDS} }}
    }}
  }}
  comments(last: 100) {{
    pageInfo {{ hasPreviousPage }}
    nodes {{
      id
      databaseId
      body
      createdAt
      lastEditedAt
      author {{ {_ACTOR_FIELDS} }}
      userContentEdits(first: 20) {{
        pageInfo {{ hasNextPage }}
        nodes {{
          editedAt
          editor {{ {_ACTOR_FIELDS} }}
        }}
      }}
    }}
  }}
"""

ISSUE_VOUCH_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name, followRenames: false) {{
    nameWithOwner
    subject: issue(number: $number) {{
      {_COMMON_VOUCH_FIELDS}
      closedAt
      timelineItems(last: 100, itemTypes: [LABELED_EVENT, UNLABELED_EVENT, RENAMED_TITLE_EVENT, REOPENED_EVENT]) {{
        totalCount
        pageInfo {{ hasPreviousPage }}
        nodes {{
          {_COMMON_TIMELINE_FRAGMENTS}
          ... on ReopenedEvent {{ id createdAt }}
        }}
      }}
    }}
  }}
}}
"""

PULL_VOUCH_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name, followRenames: false) {{
    nameWithOwner
    subject: pullRequest(number: $number) {{
      {_COMMON_VOUCH_FIELDS}
      timelineItems(
        last: 100,
        itemTypes: [
          LABELED_EVENT,
          UNLABELED_EVENT,
          RENAMED_TITLE_EVENT,
          PULL_REQUEST_COMMIT,
          HEAD_REF_FORCE_PUSHED_EVENT,
          HEAD_REF_RESTORED_EVENT,
          BASE_REF_CHANGED_EVENT,
          BASE_REF_FORCE_PUSHED_EVENT
        ]
      ) {{
        pageInfo {{ hasPreviousPage }}
        nodes {{
          {_COMMON_TIMELINE_FRAGMENTS}
          ... on PullRequestCommit {{ id commit {{ oid committedDate pushedDate }} }}
          ... on HeadRefForcePushedEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} afterCommit {{ oid }} }}
          ... on HeadRefRestoredEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} }}
          ... on BaseRefChangedEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} }}
          ... on BaseRefForcePushedEvent {{ id createdAt actor {{ {_ACTOR_FIELDS} }} }}
        }}
      }}
      headRefOid
      reviews(last: 100) {{
        pageInfo {{ hasPreviousPage }}
        nodes {{
          databaseId
          state
          submittedAt
          author {{ {_ACTOR_FIELDS} }}
          commit {{ oid }}
        }}
      }}
    }}
  }}
}}
"""

_TIMELINE_KIND_MAP = {
    "LabeledEvent": "labeled",
    "UnlabeledEvent": "unlabeled",
    "RenamedTitleEvent": "renamed",
    "ReopenedEvent": "reopened",
    "PullRequestCommit": "committed",
    "HeadRefForcePushedEvent": "head_ref_force_pushed",
    "HeadRefRestoredEvent": "head_ref_restored",
    "BaseRefChangedEvent": "base_ref_changed",
    "BaseRefForcePushedEvent": "base_ref_force_pushed",
}


def _graphql_timeline_event(node: VouchTimelineNodePayload) -> TimelineEvent:
    kind = _TIMELINE_KIND_MAP.get(node.typename or "", (node.typename or "unknown").lower())
    created_at = node.created_at
    commit_oid: str | None = None
    if node.commit is not None:
        commit_oid = node.commit.oid
        if created_at is None:
            created_at = node.commit.pushed_date
    elif node.after_commit is not None:
        commit_oid = node.after_commit.oid
    return TimelineEvent(
        id=node.id,
        event=kind,
        actor=node.actor.normalized_login if node.actor is not None else None,
        actor_id=node.actor.database_id if node.actor is not None else None,
        label=node.label.name if node.label is not None else None,
        created_at=created_at,
        commit_oid=commit_oid,
    )


async def fetch_vouch_subject(
    client: GitHubClient,
    slug: str,
    number: int,
    *,
    is_pull_request: bool = False,
    essential: bool = False,
) -> VouchSubject:
    """Fetch an atomic GraphQL snapshot of an issue or PR for vouch verification.

    When unauthenticated, GraphQL is unavailable so a minimal REST snapshot is
    returned with `edits=None`; `evaluate_vouch` fails closed on missing edit
    history rather than trusting unverified content.
    """
    if not client.auth.authenticated:
        issue = await client.get_model(f"/repos/{slug}/issues/{number}", IssuePayload, essential=essential)
        is_pr = is_pull_request or issue.is_pull_request
        head_sha: str | None = None
        if is_pr:
            pull = await client.get_model(f"/repos/{slug}/pulls/{number}", PullPayload, essential=essential)
            head_sha = pull.head.sha
        return VouchSubject(
            number=issue.number,
            state=issue.state,
            is_pull_request=is_pr,
            title=issue.title,
            body=issue.body or "",
            author=issue.user.login if issue.user is not None else None,
            labels=tuple(issue.label_names),
            created_at=issue.created_at,
            updated_at=issue.updated_at,
            closed_at=issue.closed_at,
            html_url=issue.html_url,
            head_sha=head_sha,
            timeline=(),
            timeline_complete=True,
            edits=None,
        )

    owner, name = slug.split("/", 1)
    query = PULL_VOUCH_QUERY if is_pull_request else ISSUE_VOUCH_QUERY
    data = await client.graphql(
        query,
        {"owner": owner, "name": name, "number": number},
        VouchSubjectQueryPayload,
        essential=essential,
    )
    repo = data.repository
    if repo is None:
        raise NotFoundError(f"GitHub repository {slug!r} not found", 404, resource="repository")
    if repo.name_with_owner.lower() != slug.lower():
        raise NotFoundError(
            f"GitHub repository {slug!r} resolved to {repo.name_with_owner!r}", 404, resource="repository"
        )
    node = repo.subject
    if node is None:
        kind = "pull request" if is_pull_request else "issue"
        raise NotFoundError(f"{slug} has no {kind} #{number}", 404, resource="subject")

    edits: tuple[ContentEdit, ...] | None = None
    edits_has_more = False
    if node.user_content_edits is not None:
        edits = tuple(
            ContentEdit(
                id=edit.id,
                editor=edit.editor.normalized_login if edit.editor is not None else None,
                editor_id=edit.editor.database_id if edit.editor is not None else None,
                edited_at=edit.edited_at,
            )
            for edit in node.user_content_edits.nodes
        )
        # GitHub GraphQL returns `userContentEdits` newest-first; `hasNextPage` indicates older unreturned edits.
        edits_has_more = node.user_content_edits.page_info.has_next_page

    comments = tuple(
        VouchComment(
            id=comment.id,
            author=comment.author.normalized_login if comment.author is not None else None,
            author_id=comment.author.database_id if comment.author is not None else None,
            body=comment.body,
            created_at=comment.created_at,
            last_edited_at=comment.last_edited_at,
            edits=(
                tuple(
                    ContentEdit(
                        editor=edit.editor.normalized_login if edit.editor is not None else None,
                        editor_id=edit.editor.database_id if edit.editor is not None else None,
                        edited_at=edit.edited_at,
                    )
                    for edit in comment.user_content_edits.nodes
                )
                if comment.user_content_edits is not None
                else None
            ),
            edits_complete=(
                not comment.user_content_edits.page_info.has_next_page
                if comment.user_content_edits is not None
                else False
            ),
        )
        for comment in node.comments.nodes
    )

    reviews = (
        tuple(
            PullReview(
                id=review.database_id,
                author=review.author.normalized_login if review.author is not None else None,
                author_id=review.author.database_id if review.author is not None else None,
                state=review.state,
                submitted_at=review.submitted_at,
                commit_oid=review.commit.oid if review.commit is not None else None,
            )
            for review in node.reviews.nodes
        )
        if node.reviews is not None
        else ()
    )
    reviews_complete = (
        (not node.reviews.page_info.has_previous_page) if node.reviews is not None else (not is_pull_request)
    )

    return VouchSubject(
        number=node.number,
        node_id=node.id,
        last_edited_at=node.last_edited_at,
        edit_count=node.user_content_edits.total_count if node.user_content_edits is not None else None,
        timeline_count=node.timeline_items.total_count,
        state=node.state.lower(),
        is_pull_request=is_pull_request,
        title=node.title,
        body=node.body,
        author=node.author.normalized_login if node.author is not None else None,
        author_id=node.author.database_id if node.author is not None else None,
        labels=tuple(label.name for label in node.labels.nodes),
        labels_complete=not node.labels.page_info.has_next_page,
        created_at=node.created_at,
        updated_at=node.updated_at,
        closed_at=node.closed_at,
        html_url=node.url,
        head_sha=node.head_ref_oid,
        timeline=tuple(_graphql_timeline_event(item) for item in node.timeline_items.nodes),
        timeline_complete=not node.timeline_items.page_info.has_previous_page,
        edits=edits,
        edits_has_more=edits_has_more,
        comments=comments,
        comments_complete=not node.comments.page_info.has_previous_page,
        reviews=reviews,
        reviews_complete=reviews_complete,
    )
