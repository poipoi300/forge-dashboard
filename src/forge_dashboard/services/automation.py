"""Maintainer-owned automation settings, shared by checkouts of the same GitHub repository."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import inf
from typing import TYPE_CHECKING, Annotated, Literal, Self, override

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from forge_dashboard.core.service import ActionError, NoInput, Service
from forge_dashboard.core.ui import ui
from forge_dashboard.domain.admission import AdmissionDenied, QuotaLedger, QuotaPolicy
from forge_dashboard.domain.providers import PROVIDER_ROUTE_LABELS
from forge_dashboard.domain.providers import ProviderRoute as ProviderRoute
from forge_dashboard.github.remote import GITHUB_OWNER_PATTERN, GITHUB_SLUG_PATTERN, origin_github_slug
from forge_dashboard.services.admission import ModelAdmission, provider_executable, refresh_usage

if TYPE_CHECKING:
    from forge_dashboard.services.projects import ProjectRecord

AutomationAction = Annotated[
    Literal[
        "push",
        "open-pull-request",
        "merge-branch",
        "create-issue",
        "comment",
        "close-issue",
        "reopen-issue",
        "set-labels",
        "rerun-failed-jobs",
        "queue-issue",
        "dispatch-issue",
        "review-branch",
        "review-outside-pr",
        "review-post-merge",
        "investigate-issue",
        "apply-issue-triage",
        "apply-high-severity",
    ],
    Field(
        json_schema_extra=ui(
            enum_labels={
                "push": "Push",
                "open-pull-request": "Open pull request",
                "merge-branch": "Merge branch",
                "create-issue": "Create issue",
                "comment": "Comment",
                "close-issue": "Close issue",
                "reopen-issue": "Reopen issue",
                "set-labels": "Set labels",
                "rerun-failed-jobs": "Re-run failed jobs",
                "queue-issue": "Queue issue",
                "dispatch-issue": "Start queued issue fixes",
                "review-branch": "Review agent branches",
                "review-outside-pr": "Review outside pull requests (sandboxed Claude)",
                "review-post-merge": "Review landed issue changes (sandboxed Claude)",
                "investigate-issue": "Investigate issues with Council",
                "apply-issue-triage": "Apply Council triage for maintainer-authored issues",
                "apply-high-severity": "Allow high-severity Council triage for maintainer-authored issues",
            }
        )
    ),
]
GitHubSlug = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=GITHUB_SLUG_PATTERN)]
GitHubLogin = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=GITHUB_OWNER_PATTERN)]
GITHUB_VOUCHER_PATTERN = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:\[bot\])?$"
GitHubVoucherLogin = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=GITHUB_VOUCHER_PATTERN)
]
GitHubActorId = Annotated[int, Field(ge=1)]
GitHubLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
OUTSIDE_PR_REVIEW = "outside_pr_review"
POST_MERGE_REVIEW = "post_merge_review"


class RepoAutomationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: GitHubSlug = Field(
        title="GitHub repository",
        description="Repository from the origin remote, in owner/name form.",
        json_schema_extra=ui(placeholder="owner/name"),
    )
    owner: GitHubLogin = Field(
        title="Maintainer login", description="GitHub login of the maintainer for this repository."
    )
    enabled: bool = Field(False, strict=True, title="Enable automation")
    automatic_actions: tuple[AutomationAction, ...] = Field(
        (), description="Actions allowed automatically when automation is enabled. All other actions require approval."
    )
    issue_batch_landing: bool = Field(
        False,
        strict=True,
        title="Land checked issue branches",
        description="Also requires Merge branch permission and a current independent approval. "
        "Targets open in a checkout wait for manual merge.",
    )
    provider_route: ProviderRoute = Field(
        title="Provider route",
        description="Provider account to use for this repository's automated model calls.",
        json_schema_extra=ui(enum_labels=PROVIDER_ROUTE_LABELS),
    )
    quota_weight: int = Field(
        1,
        ge=0,
        strict=True,
        title="Quota allocation weight",
        description=(
            "Relative to other enabled repositories on this provider. Zero disables automated model calls. "
            "Repositories with queued work can use idle allocation."
        ),
        json_schema_extra=ui(widget="slider"),
    )
    issue_check_retries: int = Field(
        0, ge=0, le=10, strict=True, description="Extra implementation attempts after failed issue checks."
    )
    council_high_severity_label: GitHubLabel | None = Field(
        None, description="Maintainer-applied GitHub label that corroborates a high-severity Council proposal."
    )
    council_critical_severity_label: GitHubLabel | None = Field(
        None, description="Maintainer-applied GitHub label that corroborates a critical Council proposal."
    )
    vouched_label: GitHubLabel = Field(
        "vouched",
        title="Vouched label",
        description="GitHub label marking an issue or PR as approved for automated pickup.",
        json_schema_extra=ui(placeholder="vouched"),
    )
    trusted_vouchers: tuple[GitHubVoucherLogin, ...] = Field(
        (),
        title="Trusted vouchers",
        description=(
            "Additional GitHub logins (including app bots like name[bot]) allowed to apply the vouched label "
            "alongside the maintainer."
        ),
        json_schema_extra=ui(widget="tags"),
    )
    trusted_voucher_ids: tuple[GitHubActorId, ...] = Field(
        (),
        title="Trusted voucher IDs",
        description=(
            "Optional immutable GitHub user/bot database IDs. When set, vouch checks require an ID match "
            "instead of relying on mutable logins."
        ),
        json_schema_extra=ui(advanced=True),
    )

    def allows_automatic(self, action: AutomationAction) -> bool:
        """Whether the repo policy permits this action to proceed without approval."""
        return self.enabled and action in self.automatic_actions

    def allows_outside_pr_review(self) -> bool:
        """The tool-free review sandbox uses a quota-backed Claude subscription."""
        return self.allows_automatic("review-outside-pr") and self.provider_route == "claude" and self.quota_weight > 0

    def allows_post_merge_review(self) -> bool:
        """Review confirmed landings only under their own quota-backed opt-in."""
        return self.allows_automatic("review-post-merge") and self.provider_route == "claude" and self.quota_weight > 0

    def allows_issue_batch_landing(self) -> bool:
        return self.issue_batch_landing and self.allows_automatic("merge-branch")

    def effective_vouchers(self) -> frozenset[str]:
        """Logins permitted to vouch issues or PRs for this repository (always includes the maintainer)."""
        return frozenset({self.owner, *self.trusted_vouchers})

    def is_trusted_voucher(self, login: str | None, actor_id: int | None = None) -> bool:
        """Whether `(login, actor_id)` matches this repository's trusted voucher policy."""
        if self.trusted_voucher_ids:
            return actor_id is not None and actor_id in self.trusted_voucher_ids
        return login is not None and login.strip().lower() in self.effective_vouchers()

    def allows_vouched_pickup(self) -> bool:
        """Whether verified vouched issues may be picked up automatically into a local review branch."""
        return self.allows_automatic("queue-issue")


class AutomationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    repositories: tuple[RepoAutomationPolicy, ...] = Field((), json_schema_extra=ui(columns=["repo", "enabled"]))
    claude_quota: QuotaPolicy = Field(default_factory=QuotaPolicy, title="Claude quota")
    codex_quota: QuotaPolicy = Field(default_factory=QuotaPolicy, title="Codex quota")
    grok_quota: QuotaPolicy = Field(default_factory=QuotaPolicy, title="Grok quota")

    def quota_for(self, provider: ProviderRoute) -> QuotaPolicy:
        return {"claude": self.claude_quota, "codex": self.codex_quota, "grok": self.grok_quota}[provider]

    def shares_for(self, provider: ProviderRoute) -> dict[str, float]:
        weights = {
            policy.repo: policy.quota_weight
            for policy in self.repositories
            if policy.enabled and policy.provider_route == provider and policy.quota_weight
        }
        total = sum(weights.values())
        return {repo: weight / total for repo, weight in weights.items()}

    @model_validator(mode="after")
    def _unique_repositories(self) -> Self:
        if len({policy.repo for policy in self.repositories}) != len(self.repositories):
            raise ValueError("configure each GitHub repository only once")
        return self


class ModelAdmissionError(ActionError):
    """An automated call was refused before the harness was launched."""


class ModelQuotaUnavailable(ModelAdmissionError):
    """A provider observation or its available budget prevents a reservation."""


@dataclass(frozen=True)
class ModelDispatch:
    provider: ProviderRoute
    executable: str
    pass_fds: tuple[int, ...]
    confirm: Callable[[], Awaitable[None]]
    valid_until: float = inf


class AutomationService(Service[AutomationConfig, NoInput]):
    id = "automation"
    title = "Automation"
    description = "Set repository automation permissions, provider routes, and quota limits."
    Config = AutomationConfig
    State = NoInput

    _queued_repos: Callable[[ProviderRoute], Awaitable[Collection[str]]] | None = None

    def connect_issue_queue(self, queued_repos: Callable[[ProviderRoute], Awaitable[Collection[str]]]) -> None:
        self._queued_repos = queued_repos

    @override
    async def start(self) -> None:
        self._admission = ModelAdmission(self.runtime.db, feed=refresh_usage)
        self._admission.queued_repos = self._queued_repos
        await self._admission.recover()

    @override
    async def update_config(self, config: AutomationConfig) -> AutomationConfig:
        """Activate policy only after the maintainer's settings were persisted."""
        await self._persist_config(config)
        previous = self.config
        self.config = config
        await self.on_config_changed(previous)
        return config

    def policy_for_repo(self, repo: str) -> RepoAutomationPolicy | None:
        """Look up the actual target repository. Unconfigured targets have no automatic permissions."""
        key = repo.lower()
        return next((policy for policy in self.config.repositories if policy.repo == key), None)

    async def policy_for_project(self, record: ProjectRecord) -> RepoAutomationPolicy | None:
        """Read the live origin so an edited remote cannot inherit another repository's policy."""
        if not record.is_git:
            return None
        repo = await origin_github_slug(record.path)
        return self.policy_for_repo(repo) if repo is not None else None

    async def quota_ledger(self, provider: ProviderRoute) -> QuotaLedger:
        try:
            provider_executable(provider)
            return await self._admission.refresh_ledger(provider, self.config.quota_for(provider))
        except AdmissionDenied as error:
            raise ModelQuotaUnavailable(f"model admission denied: {error}", 409) from error

    async def quota_admits(self, policy: RepoAutomationPolicy, kind: str) -> bool:
        """Whether quota admission would accept a call now, without reserving one."""
        provider = policy.provider_route
        config = self.config
        try:
            ledger = await self.quota_ledger(provider)
            demand = set(await self._queued_repos(provider)) if self._queued_repos is not None else set()
            ledger.quote(
                policy.repo,
                kind,
                config.quota_for(provider),
                config.shares_for(provider),
                demand | {policy.repo},
                time.time(),
            )
        except (ModelQuotaUnavailable, AdmissionDenied):
            return False
        return True

    @asynccontextmanager
    async def model_call(
        self, record: ProjectRecord, *, call_id: str, job_id: str, kind: str, expected_repo: str | None = None
    ) -> AsyncIterator[ModelDispatch]:
        """Bind an automated call to the live repo identity and its configured provider."""
        policy = await self.policy_for_project(record)
        if policy is None or not policy.enabled:
            raise ModelAdmissionError("model admission denied: repository automation is disabled", status=409)
        if expected_repo is not None and policy.repo != expected_repo:
            raise ModelAdmissionError("model admission denied: repository origin changed", status=409)
        if kind == "issue_fix" and not policy.allows_automatic("queue-issue"):
            raise ModelAdmissionError("model admission denied: issue queueing is disabled", status=409)
        if kind == "review" and not policy.allows_automatic("review-branch"):
            raise ModelAdmissionError("model admission denied: automatic branch review is disabled", status=409)
        if kind == OUTSIDE_PR_REVIEW and not policy.allows_outside_pr_review():
            raise ModelAdmissionError("outside PR review requires its own opt-in and a Claude quota allocation", 409)
        if kind == POST_MERGE_REVIEW and not policy.allows_post_merge_review():
            raise ModelAdmissionError("post-merge review requires its own opt-in and a Claude quota allocation", 409)
        if kind in ("council", "composer") and not policy.allows_automatic("investigate-issue"):
            raise ModelAdmissionError("model admission denied: Council investigation is disabled", status=409)
        if policy.quota_weight == 0:
            raise ModelAdmissionError("model admission denied: project allocation is zero", status=409)
        provider = policy.provider_route
        config = self.config
        dispatched = False
        try:
            with self._admission.lease(call_id) as pass_fds:
                try:
                    executable = provider_executable(provider)
                    valid_until = await self._admission.reserve(
                        provider,
                        call_id,
                        job_id=job_id,
                        repo=policy.repo,
                        kind=kind,
                        policy=config.quota_for(provider),
                        shares=config.shares_for(provider),
                    )
                except AdmissionDenied as error:
                    raise ModelQuotaUnavailable(f"model admission denied: {error}", status=409) from error

                async def confirm() -> None:
                    nonlocal dispatched
                    if await self.policy_for_project(record) != policy or self.config is not config:
                        raise ModelAdmissionError(
                            "model admission denied: repository automation policy changed during admission", status=409
                        )
                    if time.time() >= valid_until:
                        raise ModelAdmissionError(
                            "model admission denied: quota observation expired before dispatch", status=409
                        )
                    try:
                        await self._admission.start_call(provider, call_id)
                    except AdmissionDenied as error:
                        raise ModelAdmissionError(f"model admission denied: {error}", 409) from error
                    if self.config is not config or time.time() >= valid_until:
                        raise ModelAdmissionError("model admission expired or changed before dispatch", 409)
                    dispatched = True

                yield ModelDispatch(provider, executable, pass_fds, confirm, valid_until)
        finally:
            await self._admission.finish(provider, call_id, dispatched=dispatched)
