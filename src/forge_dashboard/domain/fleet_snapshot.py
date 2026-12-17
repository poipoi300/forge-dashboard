"""Read-only remote fleet inventory snapshot projection (schema v1).

Pure domain logic with no I/O: normalizes Git origins to credential-free canonical identifiers,
sanitizes URLs and free-text error/reason fields, and builds a bounded, deterministic
`FleetSnapshot` from `ProjectsService` and `ProjectServicesService` state.
"""

from __future__ import annotations

import re
import time
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from forge_dashboard.core.hosts import parse_host_name
from forge_dashboard.domain.harness import redact_text
from forge_dashboard.domain.summary import HealthLevel, Lifecycle, ProjectRole, ProjectSummary, ServiceStateName

if TYPE_CHECKING:
    from forge_dashboard.services.project_services import DeploymentStatus, ProjectServiceStatus

SNAPSHOT_SCHEMA_VERSION: Literal[1] = 1

MAX_PROJECTS = 500
MAX_SERVICES_PER_PROJECT = 64
MAX_DEPLOYMENTS_PER_PROJECT = 64
MAX_TOTAL_SERVICES = 2000
MAX_TOTAL_DEPLOYMENTS = 2000
MAX_HEALTH_REASONS = 16
MAX_TEXT_CHARS = 256
MAX_URL_CHARS = 512

_NETWORK_GIT_SCHEMES = frozenset({"http", "https", "ssh", "git"})
_DEFAULT_PORTS: dict[str, int] = {"https": 443, "http": 80, "ssh": 22, "git": 9418}
_GITHUB_HOSTS = frozenset({"github.com", "ssh.github.com"})
_ACTIVE_BOUND_STATES = frozenset({"running", "external"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")
# Match whole URL tokens and peel only trailing punctuation / unmatched outer prose brackets in `_scrub_url_in_text`.
_EMBEDDED_URL_RE = re.compile(r"""[A-Za-z][A-Za-z0-9+.-]*://[^\s"'<>]+""")


def _clamp_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3] + "..."


def _scrub_url_in_text(match: re.Match[str]) -> str:
    raw = match.group(0)
    # Strip trailing punctuation and unmatched outer prose delimiters (`)` / `]`) without truncating URLs mid-token.
    trailing = ""
    while raw and (
        raw[-1] in ".,;:"
        or (raw[-1] == ")" and raw.count(")") > raw.count("("))
        or (raw[-1] == "]" and raw.count("]") > raw.count("["))
    ):
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "[REDACTED_URL]" + trailing
    if not parts.hostname:
        if any(marker in raw for marker in ("@", "?", "#")):
            return "[REDACTED_URL]" + trailing
        return raw + trailing
    if "@" in parts.path or "@" in parts.query or "@" in parts.fragment:
        return "[REDACTED_URL]" + trailing
    try:
        port = parts.port
    except ValueError:
        return "[REDACTED_URL]" + trailing
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    netloc = f"{host}:{port}" if port is not None else host
    redacted = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    return redacted + trailing


def sanitize_snapshot_url(url: str | None, *, max_chars: int = MAX_URL_CHARS) -> str | None:
    """Return an http(s) URL with userinfo, query parameters, and fragment removed, or None."""
    if url is None:
        return None
    stripped = url.strip()
    if not stripped or _CONTROL_OR_SPACE_RE.search(stripped):
        return None
    try:
        parts = urlsplit(stripped)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    if "@" in parts.path or "@" in parts.query or "@" in parts.fragment:
        return None
    host = parts.hostname.lower()
    formatted_host = f"[{host}]" if ":" in host else host
    netloc = f"{formatted_host}:{port}" if port is not None else formatted_host
    clean = urlunsplit((scheme, netloc, parts.path, "", ""))
    return _clamp_text(clean, max_chars)


def sanitize_snapshot_text(text: str, *, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Redact credentials, tokens, and URL userinfo/query strings from free text and bound its length."""
    without_url_secrets = _EMBEDDED_URL_RE.sub(_scrub_url_in_text, text)
    redacted = redact_text(without_url_secrets)
    return _clamp_text(redacted, max_chars)


def canonical_git_origin(remote_url: str | None) -> str | None:
    """Normalize a network Git remote URL into a credential-free `<host>/<path>` identity.

    Handles `https://`, `http://`, `ssh://`, `git://`, and SCP-like `[user[:pass]@]host:path`
    remotes. Strips all credentials, query parameters, fragments, default ports, and trailing
    `.git` suffixes. Returns `None` for local filesystem paths (including Windows drive paths),
    `file://` URLs, or malformed remotes.
    """
    if remote_url is None or "\n" in remote_url or "\r" in remote_url:
        return None
    url = remote_url.strip()
    if not url or "\\" in url or _CONTROL_OR_SPACE_RE.search(url):
        return None
    if _WINDOWS_DRIVE_RE.match(url) or url.startswith(("/", "./", "../", "~")):
        return None

    port: int | None = None
    if "://" in url:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return None
        scheme = parts.scheme.lower()
        if scheme not in _NETWORK_GIT_SCHEMES or not parts.hostname:
            return None
        raw_host = parts.hostname
        raw_path = parts.path
        # Fail closed when `@` appears anywhere outside the authority (e.g., credentials containing `/`, `?`, or `#`).
        if "@" in raw_path or "@" in parts.query or "@" in parts.fragment:
            return None
        if raw_host.lower() in _GITHUB_HOSTS:
            if port in (443, 80, 22, 9418, None):
                port = None
        elif port == _DEFAULT_PORTS.get(scheme):
            port = None
    else:
        # SCP-like syntax: [user[:pass]@]host:path. Parse userinfo before stripping query/fragment so `?`/`#`
        # inside credentials cannot hide `@` and leak the credential prefix as host/path.
        if "@" in url:
            at_index = url.rfind("@")
            if any(char in url[:at_index] for char in ("/", "?", "#")):
                return None
            after_at = url[at_index + 1 :]
        else:
            after_at = url
        cleaned = re.split(r"[?#]", after_at, maxsplit=1)[0]
        if ":" not in cleaned:
            return None
        colon_index = cleaned.find(":")
        slash_index = cleaned.find("/")
        if slash_index != -1 and slash_index < colon_index:
            return None
        raw_host, raw_path = cleaned.split(":", 1)

    try:
        host = parse_host_name(raw_host)
    except ValueError:
        return None
    if host in _GITHUB_HOSTS:
        host = "github.com"

    path = raw_path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4].rstrip("/")
    if not path:
        return None
    segments = path.split("/")
    if any(not segment or segment in (".", "..") for segment in segments):
        return None
    if host == "github.com":
        path = path.lower()

    formatted_host = f"[{host}]" if ":" in host else host
    authority = f"{formatted_host}:{port}" if port is not None else formatted_host
    result = f"{authority}/{path}"
    return result if len(result) <= MAX_URL_CHARS else None


def _github_repo_from_canonical(canonical_origin: str | None) -> str | None:
    if canonical_origin is None or not canonical_origin.startswith("github.com/"):
        return None
    slug = canonical_origin.removeprefix("github.com/")
    return slug if slug.count("/") == 1 else None


# --- snapshot wire schema (v1) ---


class SnapshotModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SnapshotHealthReason(SnapshotModel):
    source: str
    level: HealthLevel
    message: str


class SnapshotGit(SnapshotModel):
    canonical_origin: str | None = None
    github_repo: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    dirty: int = 0
    ahead: int | None = None
    behind: int | None = None
    unpushed: int = 0


class SnapshotGates(SnapshotModel):
    checks_result: Literal["never-run", "running", "passing", "failing"] = "never-run"
    checks_passed: int = 0
    checks_failed: int = 0
    checks_total: int = 0
    checks_stale: bool = False
    checks_ran_at: float | None = None
    checks_sha: str | None = None
    ci_conclusion: Literal["success", "failure", "cancelled", "in_progress", "none"] = "none"
    standards_passing: int | None = None
    standards_total: int | None = None
    standards_drift: bool | None = None


class SnapshotService(SnapshotModel):
    id: str
    label: str
    state: ServiceStateName
    owner: Literal["dashboard", "external", "none"]
    host: str
    port: int | None = None
    url: str | None = None
    started_at: float | None = None
    restarts: int = 0


class SnapshotDeployment(SnapshotModel):
    id: str
    label: str
    url: str | None = None
    machine: str | None = None
    environment: str
    health: Literal["up", "down", "unchecked"]
    status_code: int | None = None
    checked_at: float | None = None
    error: str | None = None


class SnapshotProject(SnapshotModel):
    id: str
    name: str
    role: ProjectRole
    kind: str | None = None
    hidden: bool = False
    status: Lifecycle
    health: HealthLevel
    health_reasons: list[SnapshotHealthReason] = Field(default_factory=list)
    git: SnapshotGit | None = None
    gates: SnapshotGates = Field(default_factory=SnapshotGates)
    services: list[SnapshotService] = Field(default_factory=list)
    deployments: list[SnapshotDeployment] = Field(default_factory=list)


class SnapshotTotals(SnapshotModel):
    projects: int = 0
    failing: int = 0
    running_services: int = 0
    deployments_down: int = 0


class FleetSnapshot(SnapshotModel):
    """Minimal, bounded, credential-free fleet inventory snapshot for one host."""

    schema_version: Literal[1] = SNAPSHOT_SCHEMA_VERSION
    machine: str
    generated_at: float
    loaded: bool
    truncated: bool = False
    totals: SnapshotTotals = Field(default_factory=SnapshotTotals)
    projects: list[SnapshotProject] = Field(default_factory=list)


def _project_git(summary: ProjectSummary) -> SnapshotGit | None:
    if summary.git is None:
        return None
    canonical = canonical_git_origin(summary.git.origin_url)
    github_repo = _github_repo_from_canonical(canonical)
    if github_repo is None and summary.git.github_repo:
        candidate = summary.git.github_repo.lower()
        if len(candidate) <= MAX_TEXT_CHARS:
            github_repo = candidate
    return SnapshotGit(
        canonical_origin=canonical,
        github_repo=github_repo,
        branch=_clamp_text(summary.git.branch, MAX_TEXT_CHARS) if summary.git.branch is not None else None,
        head_sha=_clamp_text(summary.git.head_sha, 64) if summary.git.head_sha is not None else None,
        dirty=summary.git.dirty,
        ahead=summary.git.ahead,
        behind=summary.git.behind,
        unpushed=summary.git.unpushed,
    )


def _project_gates(summary: ProjectSummary) -> SnapshotGates:
    checks = summary.checks
    ci = summary.ci
    standards = summary.standards
    return SnapshotGates(
        checks_result=checks.result if checks is not None else "never-run",
        checks_passed=checks.passed if checks is not None else 0,
        checks_failed=checks.failed if checks is not None else 0,
        checks_total=checks.total if checks is not None else 0,
        checks_stale=checks.stale if checks is not None else False,
        checks_ran_at=checks.ran_at if checks is not None else None,
        checks_sha=_clamp_text(checks.sha, 64) if checks is not None and checks.sha is not None else None,
        ci_conclusion=ci.conclusion if ci is not None else "none",
        standards_passing=standards.passing if standards is not None else None,
        standards_total=standards.total if standards is not None else None,
        standards_drift=standards.drift if standards is not None else None,
    )


def _project_service(status: ProjectServiceStatus) -> SnapshotService:
    # SupervisedService retains its previous endpoint after stop/crash; only report bound port/url while active.
    active = status.state in _ACTIVE_BOUND_STATES
    return SnapshotService(
        id=status.service_id,
        label=_clamp_text(status.label, MAX_TEXT_CHARS),
        state=status.state,
        owner=status.owner,
        host=_clamp_text(status.host, MAX_TEXT_CHARS),
        port=status.port if active else None,
        url=sanitize_snapshot_url(status.url) if active else None,
        started_at=status.started_at if active else None,
        restarts=status.restarts,
    )


def _project_deployment(status: DeploymentStatus) -> SnapshotDeployment:
    clean_url = sanitize_snapshot_url(status.url)
    clean_error = sanitize_snapshot_text(status.error, max_chars=MAX_TEXT_CHARS) if status.error is not None else None
    return SnapshotDeployment(
        id=status.deployment_id,
        label=_clamp_text(status.label, MAX_TEXT_CHARS),
        url=clean_url,
        machine=_clamp_text(status.machine, MAX_TEXT_CHARS) if status.machine is not None else None,
        environment=_clamp_text(status.environment, MAX_TEXT_CHARS),
        health=status.health,
        status_code=status.status_code,
        checked_at=status.checked_at,
        error=clean_error,
    )


def build_fleet_snapshot(
    summaries: Sequence[ProjectSummary],
    *,
    hidden_ids: Collection[str] = (),
    services: Sequence[ProjectServiceStatus] = (),
    deployments: Sequence[DeploymentStatus] = (),
    machine: str,
    loaded: bool,
    generated_at: float | None = None,
    max_projects: int = MAX_PROJECTS,
    max_services_per_project: int = MAX_SERVICES_PER_PROJECT,
    max_deployments_per_project: int = MAX_DEPLOYMENTS_PER_PROJECT,
    max_total_services: int = MAX_TOTAL_SERVICES,
    max_total_deployments: int = MAX_TOTAL_DEPLOYMENTS,
    max_health_reasons: int = MAX_HEALTH_REASONS,
) -> FleetSnapshot:
    """Project dashboard state into a bounded, deterministic, credential-free `FleetSnapshot`.

    Totals reflect the full pre-truncation discovered inventory. `truncated` is set strictly when
    collection items are omitted by the configured bounds, never for text clamping.
    """
    ordered_summaries = sorted(summaries, key=lambda summary: summary.id)
    hidden = frozenset(hidden_ids)
    known_project_ids = {summary.id for summary in ordered_summaries}

    services_by_project: dict[str, list[ProjectServiceStatus]] = {}
    for svc in services:
        if svc.project_id in known_project_ids:
            services_by_project.setdefault(svc.project_id, []).append(svc)
    for service_items in services_by_project.values():
        service_items.sort(key=lambda item: item.service_id)

    deployments_by_project: dict[str, list[DeploymentStatus]] = {}
    for dep in deployments:
        if dep.project_id in known_project_ids:
            deployments_by_project.setdefault(dep.project_id, []).append(dep)
    for deployment_items in deployments_by_project.values():
        deployment_items.sort(key=lambda item: item.deployment_id)

    totals = SnapshotTotals(
        projects=len(ordered_summaries),
        failing=sum(1 for summary in ordered_summaries if summary.health.level is HealthLevel.FAILING),
        running_services=sum(
            1
            for project_services in services_by_project.values()
            for svc in project_services
            if svc.state in _ACTIVE_BOUND_STATES
        ),
        deployments_down=sum(
            1
            for project_deployments in deployments_by_project.values()
            for dep in project_deployments
            if dep.health == "down"
        ),
    )

    truncated = len(ordered_summaries) > max_projects
    projected_projects: list[SnapshotProject] = []
    remaining_services = max_total_services
    remaining_deployments = max_total_deployments

    for summary in ordered_summaries[:max_projects]:
        raw_reasons = summary.health.reasons
        if len(raw_reasons) > max_health_reasons:
            truncated = True
        reasons = [
            SnapshotHealthReason(
                source=reason.source,
                level=reason.level,
                message=sanitize_snapshot_text(reason.message, max_chars=MAX_TEXT_CHARS),
            )
            for reason in raw_reasons[:max_health_reasons]
        ]

        raw_services = services_by_project.get(summary.id, [])
        svc_limit = min(max_services_per_project, remaining_services)
        if len(raw_services) > svc_limit:
            truncated = True
        kept_services = [_project_service(svc) for svc in raw_services[:svc_limit]]
        remaining_services -= len(kept_services)

        raw_deployments = deployments_by_project.get(summary.id, [])
        dep_limit = min(max_deployments_per_project, remaining_deployments)
        if len(raw_deployments) > dep_limit:
            truncated = True
        kept_deployments = [_project_deployment(dep) for dep in raw_deployments[:dep_limit]]
        remaining_deployments -= len(kept_deployments)

        projected_projects.append(
            SnapshotProject(
                id=summary.id,
                name=_clamp_text(summary.name, MAX_TEXT_CHARS),
                role=summary.role,
                kind=summary.kind,
                hidden=summary.id in hidden,
                status=summary.status,
                health=summary.health.level,
                health_reasons=reasons,
                git=_project_git(summary),
                gates=_project_gates(summary),
                services=kept_services,
                deployments=kept_deployments,
            )
        )

    return FleetSnapshot(
        machine=_clamp_text(machine, MAX_TEXT_CHARS),
        generated_at=time.time() if generated_at is None else generated_at,
        loaded=loaded,
        truncated=truncated,
        totals=totals,
        projects=projected_projects,
    )
