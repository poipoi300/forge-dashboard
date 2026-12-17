"""The report an implementation harness can hand back to the dashboard."""

import re
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

MAX_AGENT_ISSUE_DEPTH = 3
REPORT_INSTRUCTIONS = (
    "If you independently verify a separate actionable problem in this repository, you may report it by "
    "ending your final answer with a ```forge-issue fenced JSON block with only `title` and `body` strings. "
    "Include evidence and omit credentials and private data. Omit the block if there is no separate problem."
)
_REPORT = re.compile(r"(?:\A|\n)```forge-issue\r?\n([\s\S]{1,12000})\r?\n```\s*\Z")


class AgentIssueReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256, pattern=r"^[^\r\n]+$")]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)]

    @classmethod
    def from_result(cls, text: str | None) -> Self | None:
        if text is None:
            return None
        match = _REPORT.search(text)
        if match is None:
            return None
        try:
            return cls.model_validate_json(match[1])
        except ValidationError:
            return None


class LandedIssueProvenance(BaseModel, frozen=True):
    receipt_id: str
    base_sha: str
    parent_generation: int


class AgentIssueOrigin(BaseModel, frozen=True):
    run_id: str
    sha: str
    parent_number: int | None = None
    depth: int
    landing: LandedIssueProvenance | None = None
