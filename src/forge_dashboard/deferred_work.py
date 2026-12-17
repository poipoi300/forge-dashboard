"""Review tracked deferred work and export source edits backed by verified issues."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import tokenize
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict
from tree_sitter_language_pack import SupportedLanguage, get_parser

from forge_dashboard import gitops
from forge_dashboard.branchwork import REVIEW_GIT_ENV
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.core.service import ActionError
from forge_dashboard.domain.agent_issue import AgentIssueReport
from forge_dashboard.github.auth import resolve_auth
from forge_dashboard.github.client import GitHubClient, GitHubError
from forge_dashboard.github.payloads import IssuePayload
from forge_dashboard.github.remote import origin_github_slug
from forge_dashboard.process.tree import minimal_env

_MARKERS = ("TODO", "FIXME")
_MARKER = re.compile(rf"\b(?:{'|'.join(_MARKERS)})\b")
_TRACKING_FILE = re.compile(r"(?:todos?|fixme)(?:\.(?:md|markdown|txt|org|rst|adoc))?", re.IGNORECASE)
_LANGUAGES: dict[str, SupportedLanguage] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".css": "css",
    ".rs": "rust",
    ".sh": "bash",
    ".bash": "bash",
    ".ps1": "powershell",
    ".md": "markdown",
    ".markdown": "markdown",
    ".html": "html",
    ".htm": "html",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".go": "go",
    ".java": "java",
}
_NEWLINE = re.compile(r"\r\n|[\r\n]")
_BLOCK_PREFIXES = {"/*": "*/", "<!--": "-->", "<#": "#>"}
_LINE_PREFIX = re.compile(r"(?://[/!]?|--|[#;%])")
_ISSUE_NOTE = re.compile(r"\bSee https://github\.com/[\w.-]+/[\w.-]+/issues/\d+\.")
_CODING = re.compile(r"coding[:=][ \t]*[-_.a-zA-Z0-9]+")
_GO_DIRECTIVE = re.compile(r"(?://(?:go:|line\b|[ \t]*\+build\b)|/\*line[ \t])")
_APPLY_LOCK_FILE = "deferred-apply.sqlite3"
_LOCAL_GIT = {**REVIEW_GIT_ENV, "GIT_ALLOW_PROTOCOL": ""}


class Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    kind: Literal["file", "comment"]
    start: int
    end: int
    line: int
    source: str


class Inventory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repo: str
    commit: str
    tracked_files: int
    entries: tuple[Entry, ...]
    unsupported_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Blob:
    mode: str
    oid: str

    @property
    def regular(self) -> bool:
        return self.mode in {"100644", "100755"}


async def _commit(repo: Path, env: Mapping[str, str]) -> str:
    root = await gitops.output(repo, "rev-parse", "--show-toplevel", env=env)
    if Path(root.rstrip("\n")).resolve() != repo.resolve():
        raise ActionError("Select the root of the repository to inventory", 422)
    return await gitops.verified_commit(repo, "HEAD", env=env)


async def _origin(repo: Path) -> str:
    slug = await origin_github_slug(repo)
    if slug is None:
        raise ActionError("The repository needs a GitHub origin", 409)
    return slug.lower()


async def _files(repo: Path, commit: str, env: Mapping[str, str]) -> dict[str, _Blob]:
    result = await gitops.run(repo, "ls-tree", "-r", "-z", commit, env=env, stdout_errors="surrogateescape")
    files: dict[str, _Blob] = {}
    for record in result.stdout.split("\0"):
        if record:
            header, path = record.split("\t", 1)
            mode, _, oid = header.split()
            files[path] = _Blob(mode, oid)
    return files


async def _text(repo: Path, blob: _Blob, env: Mapping[str, str]) -> str:
    return (await gitops.run(repo, "cat-file", "blob", blob.oid, env=env, stdout_errors="surrogateescape")).stdout


def _tracking_file(path: str) -> bool:
    return _TRACKING_FILE.fullmatch(PurePosixPath(path).name) is not None


def _python_comments(text: str) -> Iterator[tuple[int, int]]:
    starts = [0, *(match.end() for match in _NEWLINE.finditer(text))]
    raw = re.sub(rb"\r\n?", b"\n", text.encode("utf-8", "surrogateescape"))
    try:
        tokens = tokenize.tokenize(io.BytesIO(raw).readline)
        encoding = next(tokens).string
        for token in tokens:
            if token.type == tokenize.COMMENT:
                line, column = token.start
                prefix = token.line[:column].encode(encoding).decode("utf-8", "surrogateescape")
                comment = token.string.encode(encoding).decode("utf-8", "surrogateescape")
                start = starts[line - 1] + len(prefix) + int(line == 1 and text.startswith("\ufeff"))
                yield start, start + len(comment)
    except (tokenize.TokenError, SyntaxError, UnicodeError):
        return


def _comment_bytes(language: SupportedLanguage, data: bytes) -> Iterator[tuple[int, int]]:
    stack = [get_parser(language).parse(data).root_node]
    while stack:
        node = stack.pop()
        start, end = node.byte_range
        if node.type in {"comment", "line_comment", "block_comment"}:
            yield start, end
        elif language == "markdown" and node.type in {"html_block", "inline"}:
            nested: SupportedLanguage = "html" if node.type == "html_block" else "markdown_inline"
            for left, right in _comment_bytes(nested, data[start:end]):
                yield start + left, start + right
        elif language == "markdown_inline" and node.type == "html_tag":
            for left, right in _comment_bytes("html", data[start:end]):
                yield start + left, start + right
        elif language == "bash" or node.type not in {
            "string",
            "string_value",
            "string_literal",
            "quoted_attribute_value",
        }:
            stack.extend(reversed(node.named_children))


def _comments(path: str, text: str) -> Iterator[tuple[int, int]]:
    language = _LANGUAGES.get(PurePosixPath(path).suffix.lower())
    if language == "python":
        yield from _python_comments(text)
    elif language is not None:
        raw = text.encode("utf-8", "surrogateescape")
        cursor, offset = 0, 0
        for start, end in _comment_bytes(language, raw):
            base = offset + len(raw[cursor:start].decode("utf-8", "surrogateescape"))
            offset = base + len(raw[start:end].decode("utf-8", "surrogateescape"))
            cursor = end
            yield base, offset


def _entries(path: str, text: str, *, links: bool = False) -> Iterator[Entry]:
    if "\0" in text:
        return
    if _tracking_file(path):
        yield Entry(path=path, kind="file", start=0, end=len(text), line=1, source=text)
        return
    line, previous = 1, 0
    for start, end in _comments(path, text):
        source = text[start:end].rstrip("\r\n")
        if start in (0, 1) and source.startswith("#!"):
            continue
        if path.endswith(".go") and _GO_DIRECTIVE.match(source):
            continue
        if (_ISSUE_NOTE if links else _MARKER).search(source) and (
            _LINE_PREFIX.match(source)
            or any(source.startswith(opener) and source.endswith(closer) for opener, closer in _BLOCK_PREFIXES.items())
        ):
            line += len(_NEWLINE.findall(text, previous, start))
            previous = start
            yield Entry(path=path, kind="comment", start=start, end=start + len(source), line=line, source=source)


async def scan(repo: Path) -> Inventory:
    """Read one committed tree. Worktree changes and origin credentials are outside the report."""
    repo = repo.resolve()
    env = minimal_env(_LOCAL_GIT)
    commit = await _commit(repo, env)
    slug = await _origin(repo)
    files = await _files(repo, commit, env)
    candidates = await gitops.run(
        repo,
        "grep",
        "-alz",
        "--no-textconv",
        "--no-recurse-submodules",
        "-F",
        *(arg for marker in _MARKERS for arg in ("-e", marker)),
        commit,
        "--",
        check=False,
        env=env,
        stdout_errors="surrogateescape",
    )
    if candidates.exit_code not in (0, 1):
        raise gitops.GitError(f"git grep failed: {gitops.failure_reason(candidates)}")
    matching = {name.removeprefix(f"{commit}:") for name in candidates.stdout.split("\0")}
    entries: list[Entry] = []
    unsupported: list[str] = []
    for path, blob in files.items():
        if not blob.regular:
            continue
        if _tracking_file(path) or (path in matching and PurePosixPath(path).suffix.lower() in _LANGUAGES):
            entries.extend(_entries(path, await _text(repo, blob, env)))
        elif path in matching:
            unsupported.append(path)
    return Inventory(
        repo=slug,
        commit=commit,
        tracked_files=sum(blob.regular for blob in files.values()),
        entries=tuple(entries),
        unsupported_files=tuple(unsupported),
    )


def _replacement(entry: Entry, link: str) -> str:
    if entry.kind == "file":
        return f"{link}\n"
    comment = entry.source
    marker = _MARKER.search(comment)
    assert marker is not None
    for opener, closer in _BLOCK_PREFIXES.items():
        if comment.startswith(opener):
            # A nested block's prose can contain open delimiters. Replace the full parsed block.
            opening = re.match(r"/\*+[!]?", comment)
            head = opening[0] if opening else opener
            tail = comment[len(head) : -len(closer)]
            # Keep ASI line boundaries and Markdown blockquote/list prefixes.
            breaks: list[str] = []
            markdown = opener == "<!--" and PurePosixPath(entry.path).suffix.lower() in {".md", ".markdown"}
            endings = list(_NEWLINE.finditer(tail))
            for index, ending in enumerate(endings):
                prefix = re.match(r"[ \t]*(?:>[ \t]*)*" if markdown else r"[ \t]*", tail[ending.end() :])
                assert prefix is not None
                breaks.append(ending[0] + (prefix[0] if index == len(endings) - 1 else prefix[0].rstrip()))
            return f"{head} See {link}.{''.join(breaks) if breaks else ' '}{closer}"
    head = comment[: marker.start()].rstrip(" \t")
    if entry.line <= 2 and _LANGUAGES.get(PurePosixPath(entry.path).suffix.lower()) == "python":
        coding = _CODING.search(comment)
        if coding and coding[0] not in head:
            head = f"{head} {coding[0]}"
    return f"{head} See {link}."


def _line_start(entry: Entry, text: str) -> int:
    return max(text.rfind("\n", 0, entry.start), text.rfind("\r", 0, entry.start)) + 1


def _alignment_lines(path: str, text: str) -> list[str]:
    parts: list[str] = []
    previous = 0
    for start, end in _comments(path, text):
        if _MARKER.search(text, start, end) or _ISSUE_NOTE.search(text, start, end):
            parts.append(text[previous:start])
            parts.extend(_NEWLINE.findall(text, start, end))
            previous = end
    parts.append(text[previous:])
    return _NEWLINE.split("".join(parts))


def _line_slot(entry: Entry, text: str) -> int:
    start = _line_start(entry, text)
    return sum(start <= position < entry.start for position, _ in _comments(entry.path, text))


def _relocate(entry: Entry, original: str, current: str, *, links: bool = False) -> tuple[Entry, int | None]:
    old_lines = _alignment_lines(entry.path, original)
    new_lines = old_lines if current == original else _alignment_lines(entry.path, current)
    size = len(_NEWLINE.findall(entry.source)) + 1
    anchor = old_lines[entry.line - 1 : entry.line + size - 1]
    slot = _line_slot(entry, original)

    def matches(text: str, lines: list[str]) -> list[Entry]:
        return [
            other
            for other in _entries(entry.path, text, links=links)
            if other.source == entry.source
            and lines[other.line - 1 : other.line + size - 1] == anchor
            and _line_slot(other, text) == slot
        ]

    reviewed = matches(original, old_lines)
    if entry not in reviewed:
        raise ActionError("The selected entry does not match the reviewed commit", 409)
    occurrence = reviewed.index(entry) if len(reviewed) > 1 else None
    if current == original:
        return entry, occurrence
    candidates = matches(current, new_lines)
    if len(candidates) == len(reviewed):
        mapping = SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        # A reviewed occurrence can shift through insertions or earlier issue-link edits.
        # Program replacements/deletions need a fresh source review.
        if any(kind in {"delete", "replace"} for kind, *_ in mapping.get_opcodes()):
            raise ActionError("The surrounding source changed. Review a fresh inventory", 409)
        line = entry.line - 1
        for old, new, length in mapping.get_matching_blocks():
            if old <= line and line + size <= old + length:
                located = [item for item in candidates if item.line == new + (line - old) + 1]
                if len(located) == 1:
                    return located[0], occurrence
    raise ActionError("The reviewed source changed or is ambiguous in the current commit", 409)


async def _line_origin(repo: Path, env: Mapping[str, str], commit: str, entry: Entry) -> tuple[str, str]:
    if entry.kind == "file":
        ancestor = await gitops.output(
            repo, "log", "-1", "--format=%H", "--no-renames", "--diff-filter=A", commit, "--", entry.path, env=env
        )
        return ancestor.strip(), ""
    result = await gitops.output(
        repo,
        "blame",
        "--line-porcelain",
        "--no-textconv",
        "--root",
        "--ignore-revs-file",
        "",
        "-L",
        f"{entry.line},{entry.line}",
        commit,
        "--",
        entry.path,
        env=env,
    )
    header = result.partition("\n")[0].split()
    if len(header) < 3:
        raise ActionError("Git could not establish the reviewed comment's origin", 409)
    return header[0], header[1]


def _run_id(group: str, introduced: tuple[str, str], entry: Entry, text: str) -> str:
    key = json.dumps([introduced, _line_slot(entry, text)], ensure_ascii=True)
    return group + hashlib.sha256(key.encode()).hexdigest()


async def _prior_link_is_in_source(
    runtime: Runtime,
    repo: Path,
    env: Mapping[str, str],
    slug: str,
    group: str,
    entry: Entry,
    current: str,
    number: int,
) -> bool:
    origin = await runtime.writes.agent_issue_origin(slug, number)
    if origin is None or entry.kind == "file":
        return False
    link = f"https://github.com/{slug}/issues/{number}"
    if link not in current:
        return False
    file = (await _files(repo, origin.sha, env)).get(entry.path)
    if file is None or not file.regular:
        return False
    source = await _text(repo, file, env)
    for old in _entries(entry.path, source):
        if old.source != entry.source:
            continue
        introduced = await _line_origin(repo, env, origin.sha, old)
        if _run_id(group, introduced, old, source) != origin.run_id:
            continue
        replacement = _replacement(old, link)
        expected = source[: old.start] + replacement + source[old.end :]
        linked = old.model_copy(update={"source": replacement, "end": old.start + len(replacement)})
        try:
            _relocate(linked, expected, current, links=True)
        except ActionError:
            return False
        return True
    return False


def _neighbor_links(entry: Entry, original: str, located: Entry, current: str, slug: str) -> list[int]:
    def comments(text: str, selected: Entry) -> list[tuple[int, int]]:
        start = _line_start(selected, text)
        newline = _NEWLINE.search(text, selected.end)
        end = newline.start() if newline else len(text)
        return [(left, right) for left, right in _comments(selected.path, text) if start <= left < end]

    before, after = comments(original, entry), comments(current, located)
    if len(before) != len(after):
        return []
    numbers: list[int] = []
    for (left, right), (start, end) in zip(before, after, strict=True):
        old, new = original[left:right], current[start:end]
        if old == new:
            continue
        match = re.search(rf"\bSee https://github\.com/{re.escape(slug)}/issues/(\d+)\.", new)
        if match is None or not _MARKER.search(old):
            return []
        neighbor = Entry(path=entry.path, kind="comment", start=left, end=right, line=entry.line, source=old)
        if new != _replacement(neighbor, f"https://github.com/{slug}/issues/{match[1]}"):
            return []
        numbers.append(int(match[1]))
    return numbers


def _issue_link(repo: str, expected_number: int, issue: IssuePayload) -> str:
    link = f"https://github.com/{repo}/issues/{expected_number}"
    if not issue.matches_link(repo, expected_number):
        raise ActionError("GitHub did not confirm the issue link in the approved repository", 409)
    return link


@contextmanager
def _apply_lock(paths: DataPaths) -> Iterator[None]:
    # The broker's in-process lock cannot span separate CLI processes. SQLite releases this lock on exit or crash.
    paths.root.mkdir(parents=True, exist_ok=True)
    try:
        connection = sqlite3.connect(paths.root / _APPLY_LOCK_FILE, timeout=0)
    except sqlite3.Error:
        raise ActionError("Could not open the deferred-work apply lock", 409) from None
    with closing(connection) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise ActionError("Could not acquire the deferred-work apply lock", 409) from None
            raise ActionError("Another deferred-work apply is running in this data directory", 409) from None
        yield


async def _patch(repo: Path, paths: DataPaths, base: str, entry: Entry, target: str, blob: _Blob, text: str) -> bytes:
    read_env = minimal_env(_LOCAL_GIT)
    object_format = (await gitops.output(repo, "rev-parse", "--show-object-format", env=read_env)).strip()
    object_dir = (
        await gitops.output(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects", env=read_env)
    ).removesuffix("\n")
    if "\n" in object_dir or "\r" in object_dir:
        raise ActionError("The Git object directory cannot be used for an isolated patch", 409)
    env = minimal_env({**_LOCAL_GIT, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    with tempfile.TemporaryDirectory(prefix="deferred-", dir=paths.worktrees) as directory:
        patch_repo = Path(directory)
        await gitops.run(patch_repo, "init", "-q", "--template=", f"--object-format={object_format}", env=env)
        alternates = patch_repo / ".git" / "objects" / "info" / "alternates"
        alternates.write_bytes(os.fsencode(object_dir) + b"\n")
        await gitops.run(patch_repo, "read-tree", base, env=env)
        oid = (
            await gitops.run(
                patch_repo, "hash-object", "-w", "--stdin", stdin=text.encode("utf-8", "surrogateescape"), env=env
            )
        ).stdout.strip()
        if entry.path != target:
            await gitops.run(patch_repo, "update-index", "--force-remove", "--", entry.path, env=env)
        await gitops.run(patch_repo, "update-index", "--add", "--cacheinfo", blob.mode, oid, target, env=env)
        diff = await gitops.run(
            patch_repo,
            "-c",
            "core.quotepath=true",
            "diff",
            "--cached",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base,
            "--",
            env=env,
            stdout_errors="surrogateescape",
        )
        return diff.stdout.encode("utf-8", "surrogateescape")


async def apply_approved_entry(
    repo: Path, expected_repo: str, inventory: Inventory, entry_number: int, report: AgentIssueReport, paths: DataPaths
) -> bytes:
    """Submit a reviewed report and make an isolated source patch after verifying its issue."""
    repo = repo.resolve()
    env = minimal_env(_LOCAL_GIT)
    if not 1 <= entry_number <= len(inventory.entries):
        raise ActionError("Select an entry number from the detailed inventory", 422)
    slug = await _origin(repo)
    if slug != inventory.repo or slug != expected_repo.lower():
        raise ActionError("The checkout origin does not match the inventory and approved repository", 409)
    entry = inventory.entries[entry_number - 1]
    base = await _commit(repo, env)
    if inventory.commit != await gitops.verified_commit(repo, inventory.commit, env=env):
        raise ActionError("The inventory must identify the reviewed commit by its full ID", 409)
    files = await _files(repo, base, env)
    reviewed_files = files if base == inventory.commit else await _files(repo, inventory.commit, env)
    original_file = reviewed_files.get(entry.path)
    blob = files.get(entry.path)
    if original_file is None or blob is None or not original_file.regular or not blob.regular:
        raise ActionError("The reviewed path is no longer a tracked regular file", 409)
    current = await _text(repo, blob, env)
    original = current if blob.oid == original_file.oid else await _text(repo, original_file, env)
    located, _ = _relocate(entry, original, current)
    introduced = await _line_origin(repo, env, inventory.commit, entry)
    moved_history = base != inventory.commit and introduced != await _line_origin(repo, env, base, located)
    target = entry.path if entry.kind == "comment" else f"{entry.path}.issue.md"
    if target != entry.path and any(
        path.casefold() == target.casefold() or path.casefold().startswith(f"{target.casefold()}/") for path in files
    ):
        raise ActionError("The tracking file's link destination already exists", 409)
    # Work already approved for this spelling must be linked or reconciled before a new
    # occurrence can publish. Neighboring edits can change the line and its blame identity.
    identity = json.dumps([slug, entry.path, entry.kind, entry.source], ensure_ascii=True)
    report_group = f"deferred-{hashlib.sha256(identity.encode()).hexdigest()}-"
    run_id = _run_id(report_group, introduced, entry, original)

    async def confirm() -> None:
        if await _origin(repo) != slug or await gitops.head_sha(repo, env=env) != base:
            raise ActionError("The repository or source commit changed during issue submission", 409)

    storage = (paths.root, paths.database, paths.worktrees, paths.root / _APPLY_LOCK_FILE)
    if any(path.resolve().is_relative_to(repo) for path in storage):
        raise ActionError("The dashboard data directory must be outside the selected checkout", 409)
    with _apply_lock(paths):
        runtime = Runtime(paths)
        await runtime.open()
        try:
            if moved_history:
                neighbors = _neighbor_links(entry, original, located, current, slug)
                if not neighbors or not all(
                    [await runtime.writes.was_created_by_dashboard(slug, number, "") for number in neighbors]
                ):
                    raise ActionError("The reviewed entry's Git history changed. Review a fresh inventory", 409)
            receipts = await runtime.writes.other_approved_issue_receipts(slug, report_group, run_id)
            for number in receipts:
                if number is None or not await _prior_link_is_in_source(
                    runtime, repo, env, slug, report_group, entry, current, number
                ):
                    raise ActionError(
                        "An earlier approval is unresolved. Retry its original inventory before filing another.", 409
                    )
            api = GitHubClient(runtime.db, await resolve_auth())
            try:
                if not api.auth.authenticated:
                    raise ActionError("Review apply requires an existing GitHub credential", 409)
                await confirm()
                created = await runtime.writes.submit_agent_issue(
                    api,
                    slug,
                    report,
                    run_id=run_id,
                    sha=inventory.commit,
                    parent=None,
                    before_write=confirm,
                    approved=True,
                )
                _issue_link(slug, created.number, created)
                verified = await api.get_model(f"/repos/{slug}/issues/{created.number}", IssuePayload, essential=True)
                link = _issue_link(slug, created.number, verified)
                await confirm()
            except GitHubError as error:
                raise ActionError(
                    f"GitHub issue submission or verification failed (status {error.status})", 409
                ) from None
            finally:
                await api.aclose()
        finally:
            await runtime.stop()
        text = current[: located.start] + _replacement(located, link) + current[located.end :]
        return await _patch(repo, paths, base, located, target, blob, text)
