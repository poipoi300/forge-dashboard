"""Generation-bound issue state and the GitHub evidence that invalidates it."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from forge_dashboard.domain.vouch import VouchSubject


class IssueStage(StrEnum):
    UNTRUSTED = "untrusted"
    INVESTIGATING = "investigating"
    PROPOSED = "proposed"
    TRIAGED = "triaged"
    CLOSED = "closed"
    QUEUED = "queued"
    IN_PROGRESS = "in-progress"
    DONE = "done"


class IssueGeneration(BaseModel, frozen=True):
    repo: str
    number: int
    generation: int


Findings = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class IssueProposal(BaseModel, frozen=True):
    """A disposition bound to the generation under investigation."""

    summary: str = Field(min_length=1)
    disposition: Literal["triage", "close"]
    comment: Findings | None = None
    severity: Literal["low", "medium", "high", "critical"] | None = None
    effort: Literal["small", "medium", "large"] | None = None
    duplicate_of: int | None = Field(None, gt=0)
    evidence: Findings | None = None


class CouncilProposal(IssueProposal):
    """The only output the composer may submit to the dashboard."""

    model_config = ConfigDict(extra="forbid", strict=True)
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    comment: Findings

    @model_validator(mode="after")
    def validate_disposition(self) -> "CouncilProposal":
        if self.disposition == "triage" and (self.severity is None or self.effort is None or self.duplicate_of):
            raise ValueError("Triage requires severity and effort, and cannot identify a duplicate")
        if self.disposition == "close" and (self.severity is not None or self.effort is not None):
            raise ValueError("Close proposals cannot set severity or effort")
        if (self.disposition == "close" or self.severity in ("high", "critical")) and self.evidence is None:
            raise ValueError("Close and high-severity proposals require evidence")
        return self


class IssueLifecycle(BaseModel):
    ref: IssueGeneration
    stage: IssueStage
    proposal: IssueProposal | None = None
    approval: Literal["maintainer", "owner", "vouch"] | None = None
    vouch_key: str | None = None
    job_id: str | None = None
    branch_run_id: int | None = None
    attempts: int = 0
    failure: str | None = None

    def scheduling_priority(self) -> tuple[int, int, int]:
        """Rank higher severity and smaller effort first within a repository."""
        severity = self.proposal.severity if self.proposal else None
        effort = self.proposal.effort if self.proposal else None
        return (
            -("low", "medium", "high", "critical").index(severity or "medium"),
            ("small", "medium", "large").index(effort or "medium"),
            self.ref.number,
        )


class IssueEvidence(BaseModel, frozen=True):
    """Identity and audit records rather than an updatedAt timestamp or content hash."""

    node_id: str
    title: str
    body: str
    labels: tuple[str, ...]
    created_at: datetime
    edited_at: datetime | None
    edit_count: int
    edits: tuple[str, ...]
    timeline_count: int
    events: tuple[str, ...]
    open: bool

    @classmethod
    def from_subject(cls, issue: VouchSubject) -> "IssueEvidence | None":
        if issue.is_pull_request or not issue.node_id or not issue.labels_complete or issue.edits is None:
            return None
        if any(edit.id is None for edit in issue.edits) or any(event.id is None for event in issue.timeline):
            return None
        if issue.edits_has_more and issue.edit_count is None:
            return None
        if not issue.timeline_complete and issue.timeline_count is None:
            return None
        return cls(
            node_id=issue.node_id,
            title=issue.title,
            body=issue.body,
            labels=tuple(sorted(issue.labels)),
            created_at=issue.created_at,
            edited_at=issue.last_edited_at,
            edit_count=issue.edit_count if issue.edit_count is not None else len(issue.edits),
            edits=tuple(sorted(str(edit.id) for edit in issue.edits)),
            timeline_count=issue.timeline_count if issue.timeline_count is not None else len(issue.timeline),
            events=tuple(sorted(str(event.id) for event in issue.timeline)),
            open=issue.state == "open",
        )

    def change_count(self, previous: "IssueEvidence") -> int:
        if self == previous:
            return 0
        edits = max(self.edit_count - previous.edit_count, len(set(self.edits) - set(previous.edits)))
        events = max(self.timeline_count - previous.timeline_count, len(set(self.events) - set(previous.events)))
        return max(1, edits + events)
