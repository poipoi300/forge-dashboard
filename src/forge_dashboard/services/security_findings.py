"""Import local scanner reports and publish a selected redacted finding on approval."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
from pathlib import Path
from sqlite3 import Row
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from forge_dashboard import gitops, safefs
from forge_dashboard.core.service import ActionError, Done, ProjectRef, Service, action
from forge_dashboard.core.ui import ui
from forge_dashboard.domain.agent_issue import AgentIssueReport
from forge_dashboard.domain.security_findings import (
    Ecosystem,
    FindingKind,
    RedactedMatch,
    SecurityReportBundle,
    approval_digest,
    redacted_summary,
)
from forge_dashboard.github.remote import origin_github_slug
from forge_dashboard.process.tree import minimal_env
from forge_dashboard.write_broker import automatic_invocation

if TYPE_CHECKING:
    from forge_dashboard.core.runtime import Runtime
    from forge_dashboard.services.github import GitHubService
    from forge_dashboard.services.projects import ProjectRecord, ProjectsService

MAX_REPORT_BYTES = 8 * 1024 * 1024
_FINDING_FIELDS = "id, repo, kind, ecosystem, sha, issue_number"
# Advisory aliases can grow or change order while the source package stays the same.
# Match and extend the first overlapping finding inside the same SQLite write.
_INSERT_FINDING = """
INSERT INTO security_findings (id, repo, fingerprint, aliases, kind, ecosystem, sha)
VALUES (
    coalesce((
        SELECT id FROM security_findings
        WHERE repo = :repo AND fingerprint = :fingerprint
        AND (:aliases = '[]' OR EXISTS (
            SELECT 1 FROM json_each(security_findings.aliases)
            WHERE value IN (SELECT value FROM json_each(:aliases))
        ))
        ORDER BY rowid LIMIT 1
    ), :id), :repo, :fingerprint, :aliases, :kind, :ecosystem, :sha
)
ON CONFLICT (id) DO UPDATE SET aliases = (
    SELECT json_group_array(value) FROM (
        SELECT value FROM json_each(security_findings.aliases)
        UNION SELECT value FROM json_each(excluded.aliases)
        ORDER BY value
    )
)
WHERE security_findings.aliases != excluded.aliases
"""


class SecurityFindingsConfig(BaseModel):
    pass


class SecurityFindingsState(BaseModel):
    pass


class SecurityFinding(BaseModel):
    id: str = Field(json_schema_extra=ui(hidden=True))
    repo: str = Field(json_schema_extra=ui(format="code"))
    kind: FindingKind = Field(json_schema_extra=ui(hidden=True))
    ecosystem: Ecosystem | None = Field(json_schema_extra=ui(hidden=True))
    sha: str = Field(title="Source commit", json_schema_extra=ui(format="code"))
    summary: AgentIssueReport
    approval: str = Field(json_schema_extra=ui(hidden=True))
    issue_number: int | None = Field(json_schema_extra=ui(hidden=True))


class SecurityFindingList(BaseModel):
    inbox: str | None = None
    findings: list[SecurityFinding] = Field(default_factory=list)


class SecurityProjectRef(ProjectRef):
    model_config = ConfigDict(hide_input_in_errors=True)


class ApproveFindingInput(SecurityProjectRef):
    finding_id: str = Field(pattern=r"^[0-9a-f]{32}$", json_schema_extra=ui(hidden=True))
    approval: str = Field(pattern=r"^[0-9a-f]{64}$", json_schema_extra=ui(hidden=True))


class PublishedFinding(BaseModel):
    issue_number: int


def _inbox(repo: str) -> Path:
    owner, name = repo.split("/")
    return Path("reports", "security", f"owner-{owner}", f"repo-{name}.json")


def _redacted_bundle(root: Path, repo: str, checkout: Path, key: bytes) -> tuple[str, list[RedactedMatch]]:
    relative = _inbox(repo)
    try:
        if safefs.has_symlink_component(root, relative):
            raise ActionError("The report bundle path must contain no symlinks", 422)
        text = safefs.read_text(root / relative, max_bytes=MAX_REPORT_BYTES)
        if text is None:
            raise ActionError("Place a regular report bundle in the project's local inbox", 404)
        bundle = SecurityReportBundle.model_validate_json(text)
    except (ValidationError, UnicodeError):
        raise ActionError("The security report bundle is invalid", 422) from None
    except (OSError, ValueError, safefs.SymlinkRefused):
        raise ActionError("The security report bundle could not be read within the size limit", 422) from None
    if bundle.repo.lower() != repo:
        raise ActionError("The security report bundle belongs to a different repository", 409)
    # Resolve the dashboard's checkout. Report paths remain lexical data.
    checkout_paths = (Path(os.path.normpath(checkout.absolute())), checkout.resolve())
    try:
        findings = set(bundle.redacted(key, checkout_paths))
    except ValueError:
        raise ActionError("The static analysis report contains scan errors", 422) from None
    return bundle.sha, sorted(findings, key=lambda match: (match.kind, match.fingerprint, match.aliases))


def _finding(row: Row) -> SecurityFinding:
    summary = redacted_summary(row["kind"], row["ecosystem"])
    return SecurityFinding(
        **dict(row),
        summary=summary,
        approval=approval_digest(row["id"], row["repo"], row["sha"], summary),
    )


class SecurityFindingsService(Service[SecurityFindingsConfig, SecurityFindingsState]):
    id = "security-findings"
    title = "Security findings"
    description = "Private findings from local scanner reports. Publishing requires approval of a redacted summary."
    Config = SecurityFindingsConfig
    State = SecurityFindingsState

    def __init__(self, runtime: Runtime, projects: ProjectsService, github: GitHubService) -> None:
        super().__init__(runtime)
        self._projects = projects
        self._github = github

    async def _project(self, project_id: str) -> tuple[ProjectRecord, str | None]:
        try:
            project = self._projects.record(project_id)
        except ActionError:
            raise ActionError("Project unavailable", 404) from None
        repo = await origin_github_slug(project.path) if project.is_git else None
        return project, repo.lower() if repo else None

    async def _fingerprint_key(self) -> bytes:
        db = self.runtime.db
        key = await db.kv_get(self.id, "fingerprint_key")
        if key is None:
            candidate = secrets.token_hex(32)
            key = (
                candidate
                if await db.kv_compare_and_set(self.id, "fingerprint_key", None, candidate)
                else (await db.kv_get(self.id, "fingerprint_key"))
            )
        if not isinstance(key, str):
            raise ActionError("The local findings store is unavailable", 500)
        return bytes.fromhex(key)

    @action(title="Security findings", query=True)
    async def findings(self, request: SecurityProjectRef) -> SecurityFindingList:
        """Read only redacted findings for the project's current GitHub origin."""
        _, repo = await self._project(request.project_id)
        if repo is None:
            return SecurityFindingList()
        rows = await self.runtime.db.fetch_all(
            f"SELECT {_FINDING_FIELDS} FROM security_findings WHERE repo = ? ORDER BY rowid", (repo,)
        )
        return SecurityFindingList(inbox=_inbox(repo).as_posix(), findings=[_finding(row) for row in rows])

    @action(title="Import scanner reports")
    async def import_reports(self, request: SecurityProjectRef) -> Done:
        """Import Gitleaks, offline OSV-Scanner, and Semgrep results from the local inbox."""
        project, repo = await self._project(request.project_id)
        if repo is None:
            raise ActionError("Security reports need a project with a GitHub origin", 409)
        key = await self._fingerprint_key()
        sha, findings = await asyncio.to_thread(_redacted_bundle, self.runtime.paths.root, repo, project.path, key)

        commit = await gitops.run(
            project.path,
            "rev-parse",
            "--verify",
            "-q",
            "--end-of-options",
            f"{sha}^{{commit}}",
            timeout_s=10,
            check=False,
            env=minimal_env({"GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}),
        )
        if not commit.ok or commit.stdout.strip() != sha:
            raise ActionError("The source commit is unavailable in this project", 409)
        await self.runtime.db.execute_many(
            _INSERT_FINDING,
            (
                {
                    "id": uuid4().hex,
                    "repo": repo,
                    "fingerprint": match.fingerprint,
                    "aliases": json.dumps(match.aliases, separators=(",", ":")),
                    "kind": match.kind,
                    "ecosystem": match.ecosystem,
                    "sha": sha,
                }
                for match in findings
            ),
        )
        return Done(message="Security reports imported")

    @action(title="Approve and publish summary", confirm=True)
    async def approve_and_publish(self, request: ApproveFindingInput) -> PublishedFinding:
        """Create one GitHub issue using the redacted summary on the selected finding."""
        if automatic_invocation.get():
            raise ActionError("Publishing a security finding requires maintainer approval", 403)
        _, repo = await self._project(request.project_id)
        row = await self.runtime.db.fetch_one(
            f"SELECT {_FINDING_FIELDS} FROM security_findings WHERE repo = ? AND id = ?",
            (repo, request.finding_id),
        )
        if repo is None or row is None:
            raise ActionError("The finding does not belong to the project's current origin", 409)
        finding = _finding(row)
        if not hmac.compare_digest(finding.approval, request.approval):
            raise ActionError("Review the current summary before publishing", 409)
        if finding.issue_number is not None:
            return PublishedFinding(issue_number=finding.issue_number)
        try:
            issue_number = await self._github.submit_agent_issue(
                request.project_id,
                repo,
                finding.summary,
                run_id=f"security-finding-{finding.id}",
                sha=finding.sha,
                parent=None,
                approved=True,
            )
        except ActionError as error:
            raise ActionError(
                "The redacted issue could not be published. Check GitHub access and retry.", error.status
            ) from None
        await self.runtime.db.execute(
            "UPDATE security_findings SET issue_number = ? WHERE id = ?", (issue_number, finding.id)
        )
        return PublishedFinding(issue_number=issue_number)
