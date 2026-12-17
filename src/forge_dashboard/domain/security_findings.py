"""Project scanner reports into findings that contain no scanner-authored text."""

import hashlib
import hmac
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from forge_dashboard.domain.agent_issue import AgentIssueReport
from forge_dashboard.github.remote import GITHUB_SLUG_PATTERN

FindingKind = Literal["secret", "dependency", "static-analysis"]
Ecosystem = Literal["PyPI", "npm", "crates.io"]
CommitSha = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
_Nonempty = Annotated[str, Field(min_length=1)]
_ECOSYSTEMS: dict[str, Ecosystem] = {"PyPI": "PyPI", "npm": "npm", "crates.io": "crates.io"}
_TITLES: dict[FindingKind, str] = {
    "secret": "Review a potential secret exposure",
    "dependency": "Review a dependency advisory",
    "static-analysis": "Review a static analysis finding",
}
_BODIES: dict[FindingKind, str] = {
    "secret": "A local secret scan flagged a potential exposure. Review the affected source in the private report.",
    "dependency": "A local dependency audit matched an advisory. Review the affected dependency in the private report.",
    "static-analysis": "Local static analysis flagged a pattern. Review the affected source in the private report.",
}


class _ReportData(BaseModel):
    model_config = ConfigDict(strict=True)


class _SecretMatch(_ReportData):
    rule: _Nonempty = Field(alias="RuleID")
    path: _Nonempty = Field(alias="File")


class _AdvisoryGroup(_ReportData):
    ids: list[_Nonempty] = Field(min_length=1)
    aliases: list[_Nonempty] = Field(default_factory=list)


class _Package(_ReportData):
    ecosystem: str
    name: str
    version: str


class _PackageFindings(_ReportData):
    package: _Package
    groups: list[_AdvisoryGroup] = Field(default_factory=list)


class _DependencySource(_ReportData):
    packages: list[_PackageFindings]


class _DependencyReport(_ReportData):
    results: list[_DependencySource] | None


class _StaticDetails(_ReportData):
    is_ignored: bool | None = None


class _StaticMatch(_ReportData):
    check_id: _Nonempty
    path: _Nonempty
    extra: _StaticDetails


class _StaticReport(_ReportData):
    results: list[_StaticMatch]
    errors: list[object]


@dataclass(frozen=True)
class RedactedMatch:
    fingerprint: str
    kind: FindingKind
    ecosystem: Ecosystem | None = None
    aliases: tuple[str, ...] = ()


def _fingerprint(key: bytes, parts: tuple[str, ...]) -> str:
    return hmac.digest(key, json.dumps(parts).encode(), "sha256").hex()


def _path(value: str, checkout_paths: tuple[Path, ...]) -> str:
    path = Path(os.path.normpath(value))
    for checkout in checkout_paths:
        if path.is_relative_to(checkout):
            return path.relative_to(checkout).as_posix()
    return path.as_posix()


def _link_advisory_group(groups: list[set[str]], ids: set[str]) -> list[set[str]]:
    """Keep groups disjoint while joining IDs that refer to the same advisory."""
    independent = []
    for group in groups:
        if group.isdisjoint(ids):
            independent.append(group)
        else:
            ids.update(group)
    independent.append(ids)
    return independent


class SecurityReportBundle(_ReportData):
    """Operator-supplied provenance and three local scanner reports from one scan batch."""

    repo: Annotated[str, Field(pattern=GITHUB_SLUG_PATTERN)]
    sha: CommitSha
    gitleaks: list[_SecretMatch]
    osv: _DependencyReport
    semgrep: _StaticReport

    def redacted(self, key: bytes, checkout_paths: tuple[Path, ...] = ()) -> Iterator[RedactedMatch]:
        if self.semgrep.errors:
            raise ValueError("Static analysis report contains errors")
        for secret in self.gitleaks:
            match = _fingerprint(key, ("secret", secret.rule, _path(secret.path, checkout_paths)))
            yield RedactedMatch(match, "secret")
        yield from self._dependencies(key)
        for hit in self.semgrep.results:
            if not hit.extra.is_ignored:
                match = _fingerprint(key, ("static-analysis", hit.check_id, _path(hit.path, checkout_paths)))
                yield RedactedMatch(match, "static-analysis")

    def _dependencies(self, key: bytes) -> Iterator[RedactedMatch]:
        packages: dict[tuple[str, Ecosystem], list[set[str]]] = {}
        for source in self.osv.results or ():
            for finding in source.packages:
                package = finding.package
                ecosystem = _ECOSYSTEMS.get(package.ecosystem)
                if ecosystem is None:
                    continue
                subject = _fingerprint(key, ("dependency", ecosystem, package.name, package.version))
                package_key = (subject, ecosystem)
                for group in finding.groups:
                    ids = set(group.ids).union(group.aliases)
                    packages[package_key] = _link_advisory_group(packages.get(package_key, []), ids)
        for (subject, ecosystem), groups in packages.items():
            for ids in groups:
                aliases = tuple(sorted(_fingerprint(key, ("advisory", item)) for item in ids))
                yield RedactedMatch(subject, "dependency", ecosystem, aliases)


def redacted_summary(kind: FindingKind, ecosystem: Ecosystem | None) -> AgentIssueReport:
    body = _BODIES[kind]
    if ecosystem is not None:
        body = f"{body}\n\nEcosystem: {ecosystem}."
    return AgentIssueReport(title=_TITLES[kind], body=body)


def approval_digest(finding_id: str, repo: str, sha: str, summary: AgentIssueReport) -> str:
    """Bind the click to the exact stored finding, target, and displayed summary."""
    return hashlib.sha256(json.dumps([finding_id, repo, sha, summary.title, summary.body]).encode()).hexdigest()
