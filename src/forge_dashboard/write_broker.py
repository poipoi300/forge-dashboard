"""Authorize, journal, and reconcile remote writes at their dispatch boundary."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal
from weakref import WeakValueDictionary

from pydantic import JsonValue

from forge_dashboard import gitops
from forge_dashboard.core.service import ActionError
from forge_dashboard.github.client import GitHubClient, GitHubError, UnexpectedResponseError
from forge_dashboard.github.payloads import RunPayload
from forge_dashboard.github.remote import parse_github_slug
from forge_dashboard.process import tree
from forge_dashboard.services.automation import AutomationAction, AutomationService

if TYPE_CHECKING:
    from sqlite3 import Row

    from forge_dashboard.core.runtime import Runtime

request_intent: ContextVar[str | None] = ContextVar("remote_write_intent", default=None)
automatic_invocation: ContextVar[bool] = ContextVar("automatic_invocation", default=False)
Approval = Literal["explicit", "policy", "denied"]
Phase = Literal["started", "done", "failed"]
GitHubAction = Literal[
    "create-issue", "comment", "close-issue", "reopen-issue", "set-labels", "rerun-failed-jobs", "open-pull-request"
]
_GITHUB_ROUTES: Mapping[GitHubAction, tuple[Literal["POST", "PUT", "PATCH"], str, str | None]] = {
    "create-issue": ("POST", "/issues", "number"),
    "comment": ("POST", "/issues/{number}/comments", "id"),
    "close-issue": ("PATCH", "/issues/{number}", None),
    "reopen-issue": ("PATCH", "/issues/{number}", None),
    "set-labels": ("PUT", "/issues/{number}/labels", None),
    "rerun-failed-jobs": ("POST", "/actions/runs/{number}/rerun-failed-jobs", None),
    "open-pull-request": ("POST", "/pulls", "number"),
}


@contextmanager
def write_scope(key: str | None, *, automatic: bool | None = None) -> Iterator[None]:
    intent = request_intent.set(key)
    origin = automatic_invocation.set(automatic) if automatic is not None else None
    try:
        yield
    finally:
        request_intent.reset(intent)
        if origin is not None:
            automatic_invocation.reset(origin)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class _Intent:
    action: AutomationAction
    destination: str
    target: str
    key: str
    fingerprint: str

    @classmethod
    def make(
        cls, action: AutomationAction, destination: str, target: str, payload: object, scope: str | None = None
    ) -> _Intent:
        fingerprint = _digest([action, destination, target, payload])
        key = request_intent.get()
        identity = _digest([action, scope, key]) if key is not None and scope is not None else fingerprint
        return cls(action, destination, target, identity, fingerprint)


@dataclass(frozen=True)
class _PushPlan:
    checkout: Path
    remote: str
    ref: str
    sha: str
    lease_ref: str | None
    fetch_mappings: tuple[str, ...]
    untrusted: bool

    def intent(self, url: str) -> _Intent:
        slug = parse_github_slug(url)
        identity = slug.lower() if slug is not None else f"git:{_digest([self.checkout.as_posix(), url])}"
        return _Intent.make("push", identity, f"{self.ref}@{self.sha}", self.lease_ref is not None)


class WriteBroker:
    """The only dispatcher for dashboard-owned GitHub mutations and git pushes."""

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _lock(self, destination: str) -> asyncio.Lock:
        return self._locks.setdefault(destination, asyncio.Lock())

    async def was_created_by_dashboard(self, repo: str, number: int, body: str) -> bool:
        """Recognize broker-created issues even if the GitHub credential belongs to the maintainer."""
        if "<!-- forge-dashboard-write:" in body:
            return True
        row = await self._runtime.db.fetch_one(
            "SELECT 1 FROM remote_write_audit WHERE destination = ? AND action = 'create-issue' "
            "AND phase = 'done' AND receipt = ? LIMIT 1",
            (repo, number),
        )
        return row is not None

    async def _authorize(self, intent: _Intent, approved: bool) -> Approval:
        settings = self._runtime.services.get(AutomationService.id)
        policy = settings.policy_for_repo(intent.destination) if isinstance(settings, AutomationService) else None
        if approved and not automatic_invocation.get():
            return "explicit"
        if policy is not None and policy.allows_automatic(intent.action):
            return "policy"
        await self._audit(intent, "denied", "failed", failure="approval required")
        raise ActionError(f"{intent.action} needs approval for {intent.destination}", 403)

    async def _audit(
        self,
        intent: _Intent,
        approval: Approval,
        phase: Phase,
        *,
        evidence: str | None = None,
        receipt: int | None = None,
        failure: str | None = None,
    ) -> None:
        await self._runtime.db.execute(
            "INSERT INTO remote_write_audit "
            "(intent, fingerprint, action, destination, target, approval, phase, ts, evidence, receipt, failure) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                intent.key,
                intent.fingerprint,
                intent.action,
                intent.destination,
                intent.target,
                approval,
                phase,
                time.time(),
                evidence,
                receipt,
                failure,
            ),
        )

    async def _previous(self, intent: _Intent) -> Row | None:
        previous = await self._runtime.db.fetch_one(
            "SELECT fingerprint, phase, evidence, receipt, failure FROM remote_write_audit "
            "WHERE intent = ? AND approval != 'denied' ORDER BY id DESC LIMIT 1",
            (intent.key,),
        )
        if previous is not None and previous["fingerprint"] != intent.fingerprint:
            raise ActionError("this write intent was already used with a different target or payload", 409)
        return previous

    async def _execute[T](
        self,
        intent: _Intent,
        approved: bool,
        prepare: Callable[[], Awaitable[str | None]],
        reconcile: Callable[[Row], Awaitable[tuple[T, int | None] | None]],
        dispatch: Callable[[str | None], Awaitable[tuple[T, int | None]]],
    ) -> T:
        async with self._lock(f"key:{intent.key}"), self._lock(f"repo:{intent.destination}"):
            approval = await self._authorize(intent, approved)
            previous = await self._previous(intent)
            if previous is not None:
                recovered = await reconcile(previous)
                if recovered is not None:
                    result, receipt = recovered
                    if previous["phase"] != "done":
                        await self._audit(intent, approval, "done", evidence=previous["evidence"], receipt=receipt)
                    return result
            evidence = previous["evidence"] if previous is not None and previous["phase"] != "done" else await prepare()
            approval = await self._authorize(intent, approved)
            await self._audit(intent, approval, "started", evidence=evidence)
            try:
                result, receipt = await dispatch(evidence)
            except (Exception, asyncio.CancelledError) as error:
                failure = "rejected" if _request_rejected(error) else type(error).__name__
                await self._audit(intent, approval, "failed", evidence=evidence, failure=failure)
                raise
            await self._audit(intent, approval, "done", evidence=evidence, receipt=receipt)
            return result

    async def github[T](
        self,
        api: GitHubClient,
        repo: str,
        action: GitHubAction,
        body: dict[str, JsonValue],
        decode: Callable[[JsonValue], T],
        *,
        approved: bool,
        number: int | None = None,
        project_id: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        """Apply a GitHub action and recover its result from GitHub after an interrupted attempt."""
        verb, suffix, receipt_field = _GITHUB_ROUTES[action]
        path = f"/repos/{repo}{suffix.format(number=number)}"
        target = str(number) if number is not None else suffix
        if action == "open-pull-request":
            target = f"{body['head']} -> {body['base']}"
        intent = _Intent.make(action, repo.lower(), target, body, project_id or repo.lower())
        marker = f"<!-- forge-dashboard-write:{intent.key} -->"
        outgoing = {**body, "body": f"{body['body']}\n\n{marker}"} if receipt_field is not None else body

        async def prepare() -> str | None:
            if action != "rerun-failed-jobs":
                return None
            run = await api.get_model(path.removesuffix("/rerun-failed-jobs"), RunPayload, essential=True)
            return str(run.run_attempt)

        async def reconcile(previous: Row) -> tuple[T, int | None] | None:
            if receipt_field is not None:
                found = await _find_created(api, path, action, repo, body, marker, previous["receipt"])
            elif action == "rerun-failed-jobs":
                if previous["phase"] == "done" and request_intent.get() is not None:
                    return decode(None), None
                run = await api.get_model(path.removesuffix("/rerun-failed-jobs"), RunPayload, essential=True)
                if run.run_attempt <= int(previous["evidence"]):
                    if previous["failure"] == "rejected" and run.status == "completed":
                        return None
                    raise ActionError("GitHub has not settled the previous workflow re-run", 409)
                if previous["phase"] == "done" and run.status == "completed":
                    return None
                return decode(None), None
            else:
                found = await api.get_json(path, essential=True)
                if not _matches_update(action, body, found) and not (
                    previous["phase"] == "done" and request_intent.get() is not None
                ):
                    return None
            if found is None:
                return None
            return decode(found), _receipt(found, receipt_field)

        async def dispatch(_evidence: str | None) -> tuple[T, int | None]:
            if before_write is not None:
                await before_write()
            send = {"POST": api.post, "PATCH": api.patch, "PUT": api.put}[verb]
            response = await send(path, outgoing)
            result = decode(response)
            return result, _receipt(response, receipt_field)

        return await self._execute(intent, approved, prepare, reconcile, dispatch)

    async def push(
        self,
        checkout: Path,
        remote: str,
        branch: str,
        *,
        approved: bool,
        set_upstream: bool = False,
        force_with_lease: bool = False,
        commit: str | None = None,
        expected_sha: str | None = None,
        expected_repo: str | None = None,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> str | None:
        """Push one commit to the remote's authorized destinations, returning a safe failure summary."""
        await gitops.require_remote(checkout, remote)
        ref = f"refs/heads/{await gitops.require_local_branch(checkout, branch)}"
        sha = await gitops.verified_commit(checkout, commit or ref)
        if expected_sha is not None and sha != expected_sha:
            raise ActionError("The issue branch changed after checks passed", 409)
        env = tree.minimal_env(gitops.transport_env())
        urls = await gitops.run(checkout, "remote", "get-url", "--push", "--all", "--", remote, env=env, check=False)
        targets = dict.fromkeys(urls.stdout.splitlines())
        if not urls.ok or not targets or "" in targets:
            raise ActionError("this remote has no usable push URL", 409)
        if expected_repo is not None and any(
            (parse_github_slug(url) or "").lower() != expected_repo for url in targets
        ):
            raise ActionError(f"Push destination differs from issue repository {expected_repo}", 409)
        fetch = await gitops.run(checkout, "config", "--get-all", f"remote.{remote}.fetch", env=env, check=False)
        plan = _PushPlan(
            checkout,
            remote,
            ref,
            sha,
            f"refs/remotes/{remote}/{branch}" if force_with_lease else None,
            tuple(fetch.stdout.splitlines()),
            branch.startswith(gitops.DELEGATED_BRANCH_PREFIX),
        )
        destinations = [(url, plan.intent(url)) for url in targets]
        # Check the whole fan-out before dispatching to the first repository.
        key = request_intent.get()
        if len(destinations) > 1 or key is not None:
            for _, intent in destinations:
                await self._authorize(intent, approved)
        plan_key = _digest(["push", checkout.as_posix(), key]) if key is not None else None
        fingerprint = _digest([remote, ref, sha, force_with_lease, list(targets)])
        if plan_key is not None and await self._pin_push_plan(plan_key, fingerprint):
            return None
        try:
            for index, (url, intent) in enumerate(destinations, start=1):
                await self._push_to(
                    plan, url, intent, approved, update_tracking=index == len(destinations), before_write=before_write
                )
        except _PushFailed as failure:
            return str(failure)
        if set_upstream:
            await gitops.run(checkout, "config", "--replace-all", f"branch.{branch}.remote", remote)
            await gitops.run(checkout, "config", "--replace-all", f"branch.{branch}.merge", ref)
        if plan_key is not None:
            await self._runtime.db.execute("UPDATE remote_push_plans SET done = 1 WHERE intent = ?", (plan_key,))
        return None

    async def _pin_push_plan(self, key: str, fingerprint: str) -> bool:
        await self._runtime.db.execute(
            "INSERT INTO remote_push_plans (intent, fingerprint) VALUES (?, ?) ON CONFLICT (intent) DO NOTHING",
            (key, fingerprint),
        )
        plan = await self._runtime.db.fetch_one(
            "SELECT fingerprint, done FROM remote_push_plans WHERE intent = ?", (key,)
        )
        assert plan is not None
        if plan["fingerprint"] != fingerprint:
            raise ActionError("this write intent was already used with a different target or payload", 409)
        return bool(plan["done"])

    async def _push_to(
        self,
        plan: _PushPlan,
        url: str,
        intent: _Intent,
        approved: bool,
        *,
        update_tracking: bool,
        before_write: Callable[[], Awaitable[None]] | None,
    ) -> None:
        checkout, ref, sha = plan.checkout, plan.ref, plan.sha
        alias = f"forge-write-{uuid.uuid4().hex}"
        env = (
            await gitops.without_project_code(checkout, transport=True)
            if plan.untrusted
            else tree.minimal_env(gitops.transport_env())
        )
        env["FORGE_PUSH_URL"] = url
        if url.lower().startswith(("http://", "https://")):
            _transport_setting(env, f"http.{url}.followRedirects", "false")
        config = [
            f"--config-env=remote.{alias}.url=FORGE_PUSH_URL",
            f"--config-env=remote.{alias}.pushurl=FORGE_PUSH_URL",
            "-c",
            "http.followRedirects=false",
        ]
        # Transfer the original fetch mappings so a successful push updates the usual tracking refs.
        if update_tracking:
            for mapping in plan.fetch_mappings:
                config.extend(("-c", f"remote.{alias}.fetch={mapping}"))

        async def prepare() -> str | None:
            if plan.lease_ref is None:
                return None
            tracked = await gitops.run(
                checkout,
                "rev-parse",
                "--verify",
                "-q",
                "--end-of-options",
                plan.lease_ref,
                env=env,
                check=False,
            )
            return tracked.stdout.strip()

        async def reconcile(_previous: Row) -> tuple[bool, None] | None:
            await _check_pinned_url(checkout, config, env, alias, url)
            observed = await gitops.run(
                checkout, *config, "ls-remote", "--refs", "--", alias, ref, env=env, check=False
            )
            if not observed.ok:
                raise ActionError("cannot reconcile the previous push with the remote", 502)
            head, _, name = observed.stdout.strip().partition("\t")
            if name != ref:
                return None
            if head != sha:
                if not await gitops.ref_exists(checkout, f"{head}^{{commit}}"):
                    await fetch_remote(head, "--refmap=")
                if not await gitops.is_ancestor(checkout, sha, head):
                    return None
            if update_tracking and plan.fetch_mappings:
                await fetch_remote(ref)
            return True, None

        async def fetch_remote(wanted: str, *options: str) -> None:
            fetched = await gitops.run(
                checkout,
                *config,
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-auto-maintenance",
                "--no-recurse-submodules",
                *options,
                "--",
                alias,
                wanted,
                env=env,
                check=False,
            )
            if not fetched.ok:
                raise ActionError("cannot fetch the previous push's remote ref for reconciliation", 502)

        async def dispatch(evidence: str | None) -> tuple[bool, None]:
            await _check_pinned_url(checkout, config, env, alias, url)
            lease = [f"--force-with-lease={ref}:{evidence}"] if evidence is not None else []
            async with _pre_push_hook(plan, env) as hook_env:
                if before_write is not None:
                    await before_write()
                result = await gitops.run(
                    checkout,
                    *config,
                    "push",
                    "--no-mirror",
                    "--no-follow-tags",
                    "--recurse-submodules=no",
                    *lease,
                    "--",
                    alias,
                    f"{sha}:{ref}",
                    env=hook_env,
                    timeout_s=600,
                    check=False,
                )
            if not result.ok:
                raise _PushFailed("git push timed out" if result.timed_out else f"git push exited {result.exit_code}")
            return True, None

        await self._execute(intent, approved, prepare, reconcile, dispatch)


class _PushFailed(Exception):
    """Git failed to write the ref. Its raw output can contain remote credentials."""


def _request_rejected(error: BaseException) -> bool:
    return isinstance(error, GitHubError) and 400 <= error.status < 500 and error.status != 408


def _transport_setting(env: dict[str, str], key: str, value: str) -> None:
    index = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{index}"] = key
    env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(index + 1)


@asynccontextmanager
async def _pre_push_hook(plan: _PushPlan, env: dict[str, str]) -> AsyncIterator[dict[str, str]]:
    if plan.untrusted:
        yield env
        return
    hook_location = await gitops.run(
        plan.checkout, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push", env=env
    )
    hook_path = Path(hook_location.stdout.strip())
    if not hook_path.is_file() or not os.access(hook_path, os.X_OK):
        yield env
        return
    # Preserve the hook's configured remote and local ref when Git uses a pinned URL and object ID.
    with TemporaryDirectory(prefix="forge-pre-push-") as directory:
        hook = Path(directory) / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            'export GIT_CONFIG_COUNT="$FORGE_HOOK_CONFIG_COUNT"\n'
            "while read -r local_ref local_oid remote_ref remote_oid; do\n"
            '    printf "%s %s %s %s\\n" "$FORGE_HOOK_REF" "$local_oid" "$remote_ref" "$remote_oid"\n'
            'done | "$FORGE_PRE_PUSH_HOOK" "$FORGE_HOOK_REMOTE" "$2"\n',
            encoding="utf-8",
            newline="\n",
        )
        hook.chmod(0o755)
        hook_env = {
            **env,
            "FORGE_PRE_PUSH_HOOK": str(hook_path),
            "FORGE_HOOK_REMOTE": plan.remote,
            "FORGE_HOOK_REF": plan.ref,
            "FORGE_HOOK_CONFIG_COUNT": env.get("GIT_CONFIG_COUNT", "0"),
        }
        _transport_setting(hook_env, "core.hooksPath", directory)
        yield hook_env


async def _check_pinned_url(checkout: Path, config: list[str], env: dict[str, str], alias: str, url: str) -> None:
    remotes = await gitops.run(checkout, *config, "remote", "-v", env=env, check=False)
    lines = {line for line in remotes.stdout.splitlines() if line.startswith(f"{alias}\t")}
    if not remotes.ok or lines != {f"{alias}\t{url} (fetch)", f"{alias}\t{url} (push)"}:
        raise ActionError("git rewrote the pinned push destination", 409)


def _receipt(value: JsonValue, field: str | None) -> int | None:
    if field is None:
        return None
    number = value.get(field) if isinstance(value, dict) else None
    if type(number) is not int:
        raise UnexpectedResponseError("GitHub answered a write without its resource identifier")
    return number


async def _find_created(
    api: GitHubClient,
    path: str,
    action: GitHubAction,
    repo: str,
    body: Mapping[str, JsonValue],
    marker: str,
    receipt: int | None,
) -> JsonValue:
    if receipt is not None:
        resource = f"/repos/{repo}/issues/comments" if action == "comment" else path
        return await api.get_json(f"{resource}/{receipt}", essential=True)

    params: dict[str, str | int | bool] = {}
    if action == "create-issue":
        params = {"state": "all", "sort": "created", "direction": "desc"}
    elif action == "open-pull-request":
        head = str(body["head"])
        qualified_head = head if ":" in head else f"{repo.split('/')[0]}:{head}"
        params = {"state": "all", "head": qualified_head, "base": str(body["base"])}
    for page in range(1, 11):
        items = await api.get_json(path, {**params, "page": page, "per_page": 100}, essential=True)
        if not isinstance(items, list):
            raise UnexpectedResponseError("GitHub did not return a list for write reconciliation")
        for item in items:
            text = item.get("body") if isinstance(item, dict) else None
            if isinstance(text, str) and text.rstrip().endswith(marker):
                return item
        if len(items) < 100:
            return None
    raise ActionError("could not finish looking for the previous GitHub write", 409)


def _matches_update(action: GitHubAction, body: Mapping[str, JsonValue], value: JsonValue) -> bool:
    if action == "set-labels":
        if not isinstance(value, list) or not isinstance(body["labels"], list):
            return False
        names = {str(item["name"]).casefold() for item in value if isinstance(item, dict) and "name" in item}
        return names == {str(label).casefold() for label in body["labels"]}
    return isinstance(value, dict) and all(value.get(key) == expected for key, expected in body.items())
