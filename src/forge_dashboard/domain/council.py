"""Duplicate checks and inert publication of Council findings."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from forge_dashboard.domain.issue_lifecycle import CouncilProposal, IssueGeneration
from forge_dashboard.domain.vouch import VouchSubject

RECENTLY_CLOSED = timedelta(days=30)
MIN_DUPLICATE_SIMILARITY = 0.7
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


def _terms(text: str) -> set[str]:
    return {word for word in _WORDS.findall(text.casefold()) if len(word) > 2}


def duplicate_similarity(title: str, body: str, other_title: str, other_body: str) -> float:
    """Require a match on the distinctive title as well as the reported details."""
    scores: list[float] = []
    for left, right in ((title, other_title), (body, other_body)):
        a, b = _terms(left), _terms(right)
        if a or b:
            scores.append(2 * len(a & b) / (len(a) + len(b)))
    return min(scores, default=0.0)


def is_recent_issue(state: str, closed_at: datetime | None) -> bool:
    if state == "open":
        return True
    now = datetime.now(UTC)
    return state == "closed" and closed_at is not None and now - RECENTLY_CLOSED <= closed_at <= now


def duplicate_matches(source: VouchSubject, candidate: VouchSubject) -> bool:
    return (
        candidate.number != source.number
        and not candidate.is_pull_request
        and is_recent_issue(candidate.state, candidate.closed_at)
        and duplicate_similarity(source.title, source.body, candidate.title, candidate.body) >= MIN_DUPLICATE_SIMILARITY
    )


def duplicate_predates(source: VouchSubject, candidate: VouchSubject) -> bool:
    """Require GitHub history showing the candidate's current text is older than the source."""
    first_report = source.created_at
    return (
        candidate.created_at < first_report
        and (candidate.last_edited_at is None or candidate.last_edited_at < first_report)
        and candidate.edits is not None
        and not candidate.edits_has_more
        and all(edit.edited_at < first_report for edit in candidate.edits)
        and candidate.timeline_complete
        and all(
            event.created_at is not None and event.created_at < first_report
            for event in candidate.timeline
            if event.event == "renamed"
        )
    )


def findings_comment(ref: IssueGeneration, proposal: CouncilProposal) -> str:
    """Render model text verbatim as code so GitHub won't interpret mentions or Markdown."""
    findings = "\n".join(f"    {line}" for line in proposal.comment.splitlines())
    lines = ["Council findings", "", findings]
    if proposal.severity:
        lines.extend(("", f"Severity: **{proposal.severity}** · Effort: **{proposal.effort}**"))
    if proposal.duplicate_of is not None:
        lines.extend(("", f"Duplicate of https://github.com/{ref.repo}/issues/{proposal.duplicate_of}"))
    return "\n".join(lines)
