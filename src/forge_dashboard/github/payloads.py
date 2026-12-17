"""The parts of GitHub's REST and GraphQL responses the dashboard reads.

Each model names only the fields in use and ignores the rest. Fields GitHub
documents as nullable are optional; open-ended vocabularies (run status,
check conclusions) stay plain strings, so a value GitHub adds later is
handled by the rules in `facts.py` instead of failing validation.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

_WRITE_MARKER = re.compile(r"\n\n<!-- forge-dashboard-write:[0-9a-f]{64} -->\s*$")


def display_issue_body(value: str | None) -> str | None:
    return None if value is None else _WRITE_MARKER.sub("", value)


class Payload(BaseModel):
    model_config = ConfigDict(frozen=True)


class UserPayload(Payload):
    login: str


class LabelPayload(Payload):
    name: str


class MilestonePayload(Payload):
    number: int
    title: str
    state: str
    open_issues: int
    closed_issues: int


class ParentRepoPayload(Payload):
    full_name: str


class RepoPayload(Payload):
    full_name: str
    html_url: str
    description: str | None = None
    default_branch: str
    private: bool
    fork: bool
    archived: bool = False
    open_issues_count: int
    parent: ParentRepoPayload | None = None


class IssuePayload(Payload):
    """An item of the issues endpoint, which lists pull requests too (they carry `pull_request`)."""

    number: int
    title: str
    state: str
    body: str | None = None
    user: UserPayload | None = None
    html_url: str
    labels: list[LabelPayload | str] = Field(default_factory=list)
    assignees: list[UserPayload] = Field(default_factory=list)
    milestone: MilestonePayload | None = None
    comments: int = 0
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None = None
    pull_request: dict[str, object] | None = None
    _strip_marker = field_validator("body", mode="after")(display_issue_body)

    @property
    def is_pull_request(self) -> bool:
        return self.pull_request is not None

    def matches_link(self, repo: str, number: int) -> bool:
        return (
            number > 0
            and self.number == number
            and not self.is_pull_request
            and self.html_url.lower() == f"https://github.com/{repo.lower()}/issues/{number}"
        )

    @property
    def label_names(self) -> list[str]:
        return [label if isinstance(label, str) else label.name for label in self.labels]


class CommentPayload(Payload):
    id: int
    user: UserPayload | None = None
    body: str | None = None
    html_url: str
    created_at: datetime
    _strip_marker = field_validator("body", mode="after")(display_issue_body)


class GraphQLActorPayload(Payload):
    typename: str | None = Field(None, alias="__typename")
    login: str
    database_id: int | None = Field(None, alias="databaseId")

    @property
    def normalized_login(self) -> str:
        if self.typename == "Bot" and not self.login.endswith("[bot]"):
            return f"{self.login}[bot]"
        return self.login


class ForwardPageInfoPayload(Payload):
    has_next_page: bool = Field(alias="hasNextPage")


class BackwardPageInfoPayload(Payload):
    has_previous_page: bool = Field(alias="hasPreviousPage")


class ContentEditNodePayload(Payload):
    id: str | None = None
    edited_at: datetime = Field(alias="editedAt")
    editor: GraphQLActorPayload | None = None


class ContentEditConnectionPayload(Payload):
    total_count: int | None = Field(None, alias="totalCount")
    page_info: ForwardPageInfoPayload = Field(alias="pageInfo")
    nodes: list[ContentEditNodePayload]


class VouchLabelConnectionPayload(Payload):
    page_info: ForwardPageInfoPayload = Field(alias="pageInfo")
    nodes: list[LabelPayload]


class TimelineCommitPayload(Payload):
    oid: str
    committed_date: datetime | None = Field(None, alias="committedDate")
    pushed_date: datetime | None = Field(None, alias="pushedDate")


class VouchTimelineNodePayload(Payload):
    typename: str | None = Field(None, alias="__typename")
    id: str | None = None
    created_at: datetime | None = Field(None, alias="createdAt")
    actor: GraphQLActorPayload | None = None
    label: LabelPayload | None = None
    commit: TimelineCommitPayload | None = None
    after_commit: ReviewCommitPayload | None = Field(None, alias="afterCommit")


class VouchTimelineConnectionPayload(Payload):
    total_count: int | None = Field(None, alias="totalCount")
    page_info: BackwardPageInfoPayload = Field(alias="pageInfo")
    nodes: list[VouchTimelineNodePayload]


class VouchCommentNodePayload(Payload):
    id: str
    database_id: int | None = Field(None, alias="databaseId")
    author: GraphQLActorPayload | None = None
    body: str = ""
    created_at: datetime = Field(alias="createdAt")
    last_edited_at: datetime | None = Field(None, alias="lastEditedAt")
    user_content_edits: ContentEditConnectionPayload | None = Field(None, alias="userContentEdits")


class VouchCommentConnectionPayload(Payload):
    page_info: BackwardPageInfoPayload = Field(alias="pageInfo")
    nodes: list[VouchCommentNodePayload]


class ReviewCommitPayload(Payload):
    oid: str


class VouchReviewNodePayload(Payload):
    database_id: int | None = Field(None, alias="databaseId")
    author: GraphQLActorPayload | None = None
    state: str
    submitted_at: datetime | None = Field(None, alias="submittedAt")
    commit: ReviewCommitPayload | None = None


class VouchReviewConnectionPayload(Payload):
    page_info: BackwardPageInfoPayload = Field(alias="pageInfo")
    nodes: list[VouchReviewNodePayload]


class VouchSubjectNodePayload(Payload):
    id: str | None = None
    last_edited_at: datetime | None = Field(None, alias="lastEditedAt")
    number: int
    state: str
    title: str
    body: str = ""
    url: str
    author: GraphQLActorPayload | None = None
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime = Field(alias="updatedAt")
    closed_at: datetime | None = Field(None, alias="closedAt")
    head_ref_oid: str | None = Field(None, alias="headRefOid")
    labels: VouchLabelConnectionPayload
    timeline_items: VouchTimelineConnectionPayload = Field(alias="timelineItems")
    user_content_edits: ContentEditConnectionPayload | None = Field(None, alias="userContentEdits")
    comments: VouchCommentConnectionPayload
    reviews: VouchReviewConnectionPayload | None = None


class VouchSubjectRepoPayload(Payload):
    name_with_owner: str = Field(alias="nameWithOwner")
    subject: VouchSubjectNodePayload | None = None


class VouchSubjectQueryPayload(Payload):
    repository: VouchSubjectRepoPayload | None = None


class BranchRefPayload(Payload):
    ref: str
    sha: str


class PullPayload(Payload):
    number: int
    title: str
    state: str
    draft: bool = False
    merged: bool = False
    user: UserPayload | None = None
    html_url: str
    created_at: datetime
    updated_at: datetime
    head: BranchRefPayload
    base: BranchRefPayload


CommitSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class PullReviewRepoPayload(Payload):
    id: int = Field(gt=0, strict=True)
    full_name: str


class PullReviewRefPayload(Payload):
    ref: str
    sha: CommitSha
    repo: PullReviewRepoPayload | None


class PullReviewDetailPayload(Payload):
    number: int
    state: str
    author_association: str
    user: UserPayload | None
    head: PullReviewRefPayload
    base: PullReviewRefPayload
    changed_files: int = Field(ge=0, strict=True)
    additions: int = Field(ge=0, strict=True)
    deletions: int = Field(ge=0, strict=True)


class CommitShaPayload(Payload):
    sha: CommitSha


class ReviewBranchTipPayload(Payload):
    ref: str
    object: CommitShaPayload


class ReviewFilePayload(Payload):
    sha: CommitSha
    filename: str = Field(min_length=1)
    previous_filename: str | None = None
    status: Literal["added", "removed", "modified", "renamed", "copied"]
    additions: int = Field(ge=0, strict=True)
    deletions: int = Field(ge=0, strict=True)
    unified_diff: str | None = Field(None, alias="patch")


class CommitTreePayload(Payload):
    tree: CommitShaPayload


class ReviewMergeBasePayload(CommitShaPayload):
    commit: CommitTreePayload | None = None


class ReviewTreeEntryPayload(CommitShaPayload):
    path: str
    type: str


class ReviewTreePayload(CommitShaPayload):
    tree: list[ReviewTreeEntryPayload]
    truncated: bool


class PullReviewComparePayload(Payload):
    base_commit: CommitShaPayload
    merge_base_commit: ReviewMergeBasePayload
    commits: list[CommitShaPayload]
    files: list[ReviewFilePayload]


class CheckRunPayload(Payload):
    status: str
    conclusion: str | None = None


class CheckRunsPayload(Payload):
    total_count: int
    check_runs: list[CheckRunPayload]


class CombinedStatusPayload(Payload):
    state: str
    total_count: int = 0


class WorkflowPayload(Payload):
    id: int
    name: str
    path: str
    state: str


class WorkflowsPayload(Payload):
    total_count: int
    workflows: list[WorkflowPayload]


class RunPayload(Payload):
    id: int
    name: str | None = None
    display_title: str | None = None
    workflow_id: int
    run_number: int
    run_attempt: int = 1
    event: str
    head_branch: str | None = None
    head_sha: str
    status: str | None = None
    conclusion: str | None = None
    html_url: str
    created_at: datetime
    updated_at: datetime
    run_started_at: datetime | None = None


class RunsPayload(Payload):
    total_count: int
    workflow_runs: list[RunPayload]


class StepPayload(Payload):
    number: int
    name: str
    status: str
    conclusion: str | None = None


class JobPayload(Payload):
    id: int
    name: str
    status: str
    conclusion: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    html_url: str | None = None
    steps: list[StepPayload] = Field(default_factory=list)


class JobsPayload(Payload):
    total_count: int
    jobs: list[JobPayload]


class ReleasePayload(Payload):
    id: int
    tag_name: str
    name: str | None = None
    draft: bool
    prerelease: bool
    html_url: str
    body: str | None = None
    created_at: datetime
    published_at: datetime | None = None


class TagCommitPayload(Payload):
    sha: str


class TagPayload(Payload):
    name: str
    commit: TagCommitPayload


class DeploymentPayload(Payload):
    id: int
    environment: str
    ref: str
    sha: str
    description: str | None = None
    creator: UserPayload | None = None
    created_at: datetime


class DeploymentStatusPayload(Payload):
    state: str
    environment_url: str | None = None


class EnvironmentPayload(Payload):
    name: str
    html_url: str | None = None


class EnvironmentsPayload(Payload):
    total_count: int
    environments: list[EnvironmentPayload]


# --- GraphQL: one query for open pull requests with their check rollup ---


class RollupPayload(Payload):
    state: Literal["EXPECTED", "ERROR", "FAILURE", "PENDING", "SUCCESS"]


class CommitPayload(Payload):
    status_check_rollup: RollupPayload | None = Field(None, alias="statusCheckRollup")


class CommitNodePayload(Payload):
    commit: CommitPayload


class CommitConnectionPayload(Payload):
    nodes: list[CommitNodePayload]


class AuthorPayload(Payload):
    login: str


class PullNodePayload(Payload):
    number: int
    title: str
    is_draft: bool = Field(alias="isDraft")
    url: str
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime = Field(alias="updatedAt")
    head_ref_name: str = Field(alias="headRefName")
    head_ref_oid: str = Field(alias="headRefOid")
    base_ref_name: str = Field(alias="baseRefName")
    author: AuthorPayload | None = None
    commits: CommitConnectionPayload


class PullConnectionPayload(Payload):
    total_count: int = Field(alias="totalCount")
    nodes: list[PullNodePayload]


class PullRepositoryPayload(Payload):
    pull_requests: PullConnectionPayload = Field(alias="pullRequests")


class PullQueryPayload(Payload):
    repository: PullRepositoryPayload
