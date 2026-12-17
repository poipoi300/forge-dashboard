"""Duplicate checks and inert publication of Council findings."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from forge_dashboard.domain.issue_lifecycle import CouncilProposal, IssueGeneration
from forge_dashboard.domain.vouch import VouchSubject

if TYPE_CHECKING:
    from forge_dashboard.github.payloads import IssuePayload

RECENTLY_CLOSED = timedelta(days=30)
MIN_DUPLICATE_SIMILARITY = 0.7
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)

type _ReportTerms = tuple[set[str], set[str]]


def _terms(text: str) -> set[str]:
    return {word for word in _WORDS.findall(text.casefold()) if len(word) > 2}


def duplicate_similarity(
    title: str, body: str, other_title: str, other_body: str, *, require_title: bool = False
) -> float:
    """Compare evidence from the title and body, with title evidence required for suggestions."""
    return _similarity(_report_terms(title, body), _report_terms(other_title, other_body), require_title=require_title)


def _report_terms(title: str, body: str) -> _ReportTerms:
    return _terms(title), _terms(body)


def _similarity(left: _ReportTerms, right: _ReportTerms, *, require_title: bool) -> float:
    if require_title and not (left[0] and right[0]):
        return 0.0
    scores: list[float] = []
    for a, b in zip(left, right, strict=True):
        if a or b:
            scores.append(2 * len(a & b) / (len(a) + len(b)))
    return min(scores, default=0.0)


def is_recent_issue(state: str, closed_at: datetime | None, *, now: datetime | None = None) -> bool:
    if state == "open":
        return True
    now = now if now is not None else datetime.now(UTC)
    return state == "closed" and closed_at is not None and now - RECENTLY_CLOSED <= closed_at <= now


def likely_duplicate_groups(issues: Iterable[IssuePayload]) -> list[list[int]]:
    """Suggest direct matches to the oldest observed report, with its number first."""
    now = datetime.now(UTC)
    groups: list[tuple[_ReportTerms, list[int]]] = []
    for issue in sorted(issues, key=lambda item: (item.created_at, item.number)):
        if issue.is_pull_request or not is_recent_issue(issue.state, issue.closed_at, now=now):
            continue
        terms = _report_terms(issue.title, issue.body or "")
        for canonical, numbers in groups:
            if _similarity(canonical, terms, require_title=True) >= MIN_DUPLICATE_SIMILARITY:
                numbers.append(issue.number)
                break
        else:
            groups.append((terms, [issue.number]))
    return [numbers for _, numbers in groups if len(numbers) > 1]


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
