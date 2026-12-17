"""Multi-provider coding-agent insight: sessions and live processes across Claude, Codex, Grok, OpenCode, and T3.

Each reader leaves source files untouched: file-backed transcripts and Codex cwd
headers cache by `(size, mtime_ns)`, SQLite stores are opened read-only and an
orphaned WAL is recovered from a temporary copy rather than in the source
directory (`_open_sqlite_snapshot`), and the process API publishes only
allowlisted metadata without raw argv so provider CLI secrets can never leak.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

import psutil
from pydantic import BaseModel, Field

from forge_dashboard.core.ui import ui
from forge_dashboard.domain import claude_sessions
from forge_dashboard.domain.claude_sessions import TranscriptIndex
from forge_dashboard.domain.providers import SessionProvider as SessionProvider
from forge_dashboard.domain.session_models import MAX_PROMPT_CHARS as MAX_PROMPT_CHARS
from forge_dashboard.domain.session_models import AgentSession as AgentSession
from forge_dashboard.domain.session_models import one_line_prompt
from forge_dashboard.domain.summary import AgentFacts
from forge_dashboard.process.ports import path_is_within

CLAUDE_CODE_PACKAGE = "@anthropic-ai/claude-code"
CODEX_PACKAGE = "@openai/codex"
OPENCODE_PACKAGE = "opencode"
T3_PACKAGE = "@t3tools"
_LAUNCHERS = frozenset({"node", "bun", "electron"})
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".exe")
_DIRECT_EXECUTABLES: dict[str, SessionProvider] = {
    "claude": "claude",
    "codex": "codex",
    "grok": "grok",
    "opencode": "opencode",
    "t3": "t3",
    "t3code": "t3",
}
_CODEX_SKIP_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
)
_SQLITE_TIMEOUT_S = 1.0
_GROK_HISTORY = "chat_history.jsonl"


class AgentProcess(BaseModel):
    """Allowlisted metadata for a running coding-agent process (raw argv intentionally omitted)."""

    pid: int
    provider: SessionProvider = Field("claude", json_schema_extra=ui(format="badge"))
    started_at: float = Field(json_schema_extra=ui(format="relative-time", short_label="started"))
    cwd: str = Field(json_schema_extra=ui(format="path"))


@dataclass(frozen=True)
class SessionSources:
    """On-disk locations scanned for multi-provider agent sessions."""

    claude_projects_dir: Path
    codex_sessions_dir: Path
    grok_sessions_dir: Path
    opencode_db_path: Path
    t3_state_db_path: Path


def default_codex_sessions_dir() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return (Path(configured) if configured else Path.home() / ".codex") / "sessions"


def default_grok_sessions_dir() -> Path:
    configured = os.environ.get("GROK_HOME")
    return (Path(configured) if configured else Path.home() / ".grok") / "sessions"


def default_opencode_db_path() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    root = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return root / "opencode" / "opencode.db"


def default_t3_state_db_path() -> Path:
    configured = os.environ.get("T3CODE_HOME")
    return (Path(configured) if configured else Path.home() / ".t3") / "userdata" / "statev2.sqlite"


def resolve_sources(
    *,
    claude_projects_dir: str | None = None,
    codex_sessions_dir: str | None = None,
    grok_sessions_dir: str | None = None,
    opencode_db_path: str | None = None,
    t3_state_db_path: str | None = None,
) -> SessionSources:
    return SessionSources(
        claude_projects_dir=Path(claude_projects_dir)
        if claude_projects_dir
        else claude_sessions.default_projects_dir(),
        codex_sessions_dir=Path(codex_sessions_dir) if codex_sessions_dir else default_codex_sessions_dir(),
        grok_sessions_dir=Path(grok_sessions_dir) if grok_sessions_dir else default_grok_sessions_dir(),
        opencode_db_path=Path(opencode_db_path) if opencode_db_path else default_opencode_db_path(),
        t3_state_db_path=Path(t3_state_db_path) if t3_state_db_path else default_t3_state_db_path(),
    )


def _iso_epoch(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    # Python 3.12's fromisoformat accepts up to 6 fractional digits; trim nanosecond timestamps like Grok's.
    if "." in normalized:
        head, _, rest = normalized.partition(".")
        sign_index = next((idx for idx, ch in enumerate(rest) if ch in "+-"), len(rest))
        fraction, tz = rest[:sign_index], rest[sign_index:]
        if len(fraction) > 6:
            normalized = f"{head}.{fraction[:6]}{tz}"
    try:
        moment = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return (moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)).timestamp()


def _codex_prompt(content: object) -> str | None:
    """The first text block of a Codex message that is not an injected wrapper such as `<environment_context>`."""
    parts = [content] if isinstance(content, str) else content if isinstance(content, list) else []
    for part in parts:
        text = part.get("text") if isinstance(part, dict) else part
        if isinstance(text, str) and text.strip() and not text.lstrip().startswith(_CODEX_SKIP_PREFIXES):
            return text
    return None


@dataclass
class _CodexCwdEntry:
    stamp: tuple[int, int]
    cwd: str | None


@dataclass
class _CodexCacheEntry:
    stamp: tuple[int, int]
    session: AgentSession | None


@dataclass
class _GrokCacheEntry:
    stamp: tuple[tuple[int, int], tuple[int, int] | None, str]
    session: AgentSession | None


@dataclass
class _SqliteCacheEntry:
    stamp: tuple[tuple[int, int] | None, tuple[int, int] | None, bool]
    sessions: tuple[AgentSession, ...]


def _peek_codex_cwd(path: Path) -> str | None:
    """Read only the leading `session_meta` line so unrelated multi-megabyte rollouts are never parsed."""
    try:
        with path.open("rb") as handle:
            first_line = handle.readline()
    except OSError:
        return None
    if not first_line.endswith(b"\n"):
        return None
    try:
        record = json.loads(first_line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    cwd = payload.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns)


class AgentSessionIndex:
    """Shared incremental cache across Claude, Codex, Grok, OpenCode, and T3 stores."""

    def __init__(self) -> None:
        self.claude = TranscriptIndex()
        self._codex_cwds: dict[Path, _CodexCwdEntry] = {}
        self._codex: dict[Path, _CodexCacheEntry] = {}
        self._grok: dict[Path, _GrokCacheEntry] = {}
        self._opencode: dict[Path, _SqliteCacheEntry] = {}
        self._t3: dict[Path, _SqliteCacheEntry] = {}

    def codex_cwd(self, path: Path) -> str | None:
        stamp = _file_stamp(path)
        if stamp is None:
            self._codex_cwds.pop(path, None)
            self._codex.pop(path, None)
            return None
        cached = self._codex_cwds.get(path)
        if cached is not None and cached.stamp == stamp:
            return cached.cwd
        cwd = _peek_codex_cwd(path)
        self._codex_cwds[path] = _CodexCwdEntry(stamp, cwd)
        return cwd

    def codex_session(self, path: Path) -> AgentSession | None:
        stamp = _file_stamp(path)
        if stamp is None:
            self._codex.pop(path, None)
            self._codex_cwds.pop(path, None)
            return None
        cached = self._codex.get(path)
        if cached is not None and cached.stamp == stamp:
            return cached.session
        session = _parse_codex_file(path)
        self._codex[path] = _CodexCacheEntry(stamp, session)
        return session

    def grok_session(self, summary_path: Path, cwd: str) -> AgentSession | None:
        summary_stamp = _file_stamp(summary_path)
        if summary_stamp is None:
            self._grok.pop(summary_path, None)
            return None
        # The session links its chat history once that file exists, and carries the workspace it was found in.
        stamp = (summary_stamp, _file_stamp(summary_path.parent / _GROK_HISTORY), cwd)
        cached = self._grok.get(summary_path)
        if cached is not None and cached.stamp == stamp:
            return cached.session
        session = _parse_grok_summary(summary_path, cwd)
        self._grok[summary_path] = _GrokCacheEntry(stamp, session)
        return session

    def opencode_all(self, db_path: Path) -> tuple[AgentSession, ...]:
        return _cached_sqlite_sessions(self._opencode, db_path, _read_opencode_db)

    def t3_all(self, db_path: Path) -> tuple[AgentSession, ...]:
        return _cached_sqlite_sessions(self._t3, db_path, _read_t3_db)


def _cached_sqlite_sessions(
    cache: dict[Path, _SqliteCacheEntry], db_path: Path, read: Callable[[Path], list[AgentSession] | None]
) -> tuple[AgentSession, ...]:
    """A store's sessions, read again only when the database or its WAL changed.

    The key also holds whether a `-shm` index exists, since that decides whether the snapshot can see the WAL at all
    (see `_open_sqlite_snapshot`); a writer attaching changes it without touching either file. A failed read keeps
    the sessions last read, so a store busy for a moment does not empty the page.
    """
    stamp = (_file_stamp(db_path), _file_stamp(Path(f"{db_path}-wal")), Path(f"{db_path}-shm").exists())
    if stamp[0] is None:
        cache.pop(db_path, None)
        return ()
    cached = cache.get(db_path)
    if cached is not None and cached.stamp == stamp:
        return cached.sessions
    loaded = read(db_path)
    if loaded is None:
        return cached.sessions if cached is not None else ()
    sessions = tuple(loaded)
    cache[db_path] = _SqliteCacheEntry(stamp, sessions)
    return sessions


DEFAULT_INDEX = AgentSessionIndex()


def _parse_codex_file(path: Path) -> AgentSession | None:
    session_id = path.stem
    cwd: str | None = None
    first_ts: float | None = None
    last_ts: float | None = None
    first_prompt: str | None = None
    message_count = 0
    # Codex writes wrapper messages before the user types anything; a rollout of wrappers alone is no session.
    has_conversation = False
    try:
        raw_lines = path.read_bytes().splitlines()
    except OSError:
        return None
    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        ts = _iso_epoch(record.get("timestamp"))
        if ts is not None:
            first_ts = ts if first_ts is None else min(first_ts, ts)
            last_ts = ts if last_ts is None else max(last_ts, ts)
        kind = record.get("type")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "session_meta":
            raw_id = payload.get("session_id") or payload.get("id")
            if isinstance(raw_id, str) and raw_id:
                session_id = raw_id
            raw_cwd = payload.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd:
                cwd = raw_cwd
            meta_ts = _iso_epoch(payload.get("timestamp"))
            if meta_ts is not None:
                first_ts = meta_ts if first_ts is None else min(first_ts, meta_ts)
                last_ts = meta_ts if last_ts is None else max(last_ts, meta_ts)
        elif kind == "response_item" and payload.get("type") == "message":
            role = payload.get("role")
            if role in ("user", "assistant"):
                message_count += 1
                prompt = _codex_prompt(payload.get("content")) if role == "user" else None
                has_conversation = has_conversation or role == "assistant" or prompt is not None
                if first_prompt is None and prompt is not None:
                    first_prompt = one_line_prompt(prompt)
    if first_ts is None or last_ts is None or not has_conversation:
        return None
    return AgentSession(
        id=session_id,
        provider="codex",
        start=first_ts,
        end=last_ts,
        duration_s=max(0.0, last_ts - first_ts),
        first_prompt=first_prompt,
        cwd=cwd,
        message_count=message_count,
        transcript_path=str(path),
    )


def _inside(project_path: Path) -> Callable[[str], bool]:
    """`path_is_within(cwd, project_path)`, resolving each distinct cwd once.

    Stores hold thousands of sessions from a few dozen directories, and resolving a path costs a system call per
    component, so one scan per project resolves directories rather than sessions.
    """
    verdicts: dict[str, bool] = {}

    def inside(cwd: str) -> bool:
        if cwd not in verdicts:
            verdicts[cwd] = path_is_within(cwd, project_path)
        return verdicts[cwd]

    return inside


def codex_sessions_for_project(
    codex_dir: Path, project_path: Path, *, index: AgentSessionIndex = DEFAULT_INDEX
) -> list[AgentSession]:
    """Codex rollout transcripts whose recorded `cwd` lies inside `project_path`."""
    if not codex_dir.is_dir():
        return []
    found: list[AgentSession] = []
    inside = _inside(project_path)
    for path in sorted(codex_dir.rglob("*.jsonl")):
        cwd = index.codex_cwd(path)
        if cwd is None or not inside(cwd):
            continue
        session = index.codex_session(path)
        if session is not None:
            found.append(session)
    return sorted(found, key=lambda s: (-s.end, s.id))


def _parse_grok_summary(summary_path: Path, cwd: str) -> AgentSession | None:
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    start = _iso_epoch(data.get("created_at"))
    end = _iso_epoch(data.get("updated_at") or data.get("last_active_at")) or start
    messages = data.get("num_chat_messages")
    if not isinstance(messages, int) or isinstance(messages, bool):
        alt = data.get("num_messages")
        messages = alt if isinstance(alt, int) and not isinstance(alt, bool) else 0
    if start is None or end is None or messages <= 0:
        return None
    title = data.get("generated_title") or data.get("session_summary")
    prompt = one_line_prompt(title) if isinstance(title, str) and title.strip() else None
    history = summary_path.with_name(_GROK_HISTORY)
    return AgentSession(
        id=summary_path.parent.name,
        provider="grok",
        start=start,
        end=max(start, end),
        duration_s=max(0.0, end - start),
        first_prompt=prompt,
        cwd=cwd,
        message_count=messages,
        transcript_path=str(history if history.is_file() else summary_path),
    )


def _listing(directory: Path) -> list[Path]:
    """A directory's entries in order, or none when Grok removes it or it cannot be read mid-scan."""
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def grok_sessions_for_project(
    grok_dir: Path, project_path: Path, *, index: AgentSessionIndex = DEFAULT_INDEX
) -> list[AgentSession]:
    """Grok CLI sessions stored under URL-encoded workspace directories inside `project_path`."""
    if not grok_dir.is_dir():
        return []
    found: list[AgentSession] = []
    for workspace_dir in _listing(grok_dir):
        if not workspace_dir.is_dir():
            continue
        decoded_cwd = unquote(workspace_dir.name)
        if not path_is_within(decoded_cwd, project_path):
            continue
        for session_dir in _listing(workspace_dir):
            if not session_dir.is_dir():
                continue
            summary = session_dir / "summary.json"
            if not summary.is_file():
                continue
            session = index.grok_session(summary, decoded_cwd)
            if session is not None:
                found.append(session)
    return sorted(found, key=lambda s: (-s.end, s.id))


_MAX_WAL_RECOVERY_COPY_BYTES = 64 * 1024 * 1024


@contextmanager
def _open_sqlite_snapshot(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a SQLite database read-only without mutating source directories or copying large stores.

    - Without a non-empty `-wal` sidecar, opens directly with `mode=ro&immutable=1` (zero copies, zero sidecars).
    - With both non-empty `-wal` and `-shm` (an active WAL writer such as T3 Code), attaches directly with
      `mode=ro` (zero copies, sees committed WAL frames, creates no new files).
    - Only when a non-empty `-wal` exists without `-shm` (orphan uncheckpointed WAL) and the DB and WAL together
      are within `_MAX_WAL_RECOVERY_COPY_BYTES` does it copy to a temporary directory so WAL recovery never
      touches the source directory; larger stores fall back to `mode=ro&immutable=1`.

    The sidecars are checked before opening, so a writer that closes in between can still leave SQLite to
    create them for a `mode=ro` open.
    """
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    try:
        wal_nonempty = wal_path.is_file() and wal_path.stat().st_size > 0
        shm_exists = shm_path.is_file()
    except OSError:
        wal_nonempty = False
        shm_exists = False

    if not wal_nonempty:
        uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S)) as connection:
            yield connection
        return

    if shm_exists:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S)) as connection:
            yield connection
        return

    if db_path.stat().st_size + wal_path.stat().st_size > _MAX_WAL_RECOVERY_COPY_BYTES:
        uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S)) as connection:
            yield connection
        return

    with tempfile.TemporaryDirectory(prefix="forge-sqlite-ro-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        copy_path = tmp_root / db_path.name
        shutil.copy2(db_path, copy_path)
        shutil.copy2(wal_path, tmp_root / f"{db_path.name}-wal")
        uri = f"{copy_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S)) as connection:
            yield connection


def _read_opencode_db(db_path: Path) -> list[AgentSession] | None:
    if not db_path.is_file():
        return []
    try:
        with _open_sqlite_snapshot(db_path) as connection:
            rows = connection.execute(
                "SELECT s.id, s.directory, s.title, s.time_created, s.time_updated, COUNT(m.id) "
                "FROM session s LEFT JOIN message m ON m.session_id = s.id "
                "WHERE s.time_archived IS NULL "
                "GROUP BY s.id"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return None
    found: list[AgentSession] = []
    for session_id, directory, title, created_ms, updated_ms, count in rows:
        if not isinstance(directory, str) or not directory:
            continue
        if not isinstance(created_ms, int | float) or not isinstance(updated_ms, int | float):
            continue
        start, end = float(created_ms) / 1000.0, float(updated_ms) / 1000.0
        prompt = one_line_prompt(title) if isinstance(title, str) and title.strip() else None
        found.append(
            AgentSession(
                id=str(session_id),
                provider="opencode",
                start=start,
                end=max(start, end),
                duration_s=max(0.0, end - start),
                first_prompt=prompt,
                cwd=directory,
                message_count=int(count or 0),
                transcript_path=str(db_path),
            )
        )
    return found


def opencode_sessions_for_project(
    db_path: Path, project_path: Path, *, index: AgentSessionIndex = DEFAULT_INDEX
) -> list[AgentSession]:
    """OpenCode sessions recorded in `opencode.db` whose directory lies inside `project_path`."""
    inside = _inside(project_path)
    found = [s for s in index.opencode_all(db_path) if s.cwd is not None and inside(s.cwd)]
    return sorted(found, key=lambda s: (-s.end, s.id))


def _read_t3_db(db_path: Path) -> list[AgentSession] | None:
    if not db_path.is_file():
        return []
    try:
        with _open_sqlite_snapshot(db_path) as connection:
            rows = connection.execute(
                "SELECT t.thread_id, p.workspace_root, t.title, t.created_at, t.updated_at, "
                "COALESCE(c.item_count, 0) "
                "FROM orchestration_v2_projection_threads t "
                "JOIN projection_projects p ON p.project_id = t.project_id "
                "LEFT JOIN orchestration_v2_projection_thread_item_counts c ON c.thread_id = t.thread_id "
                "WHERE t.deleted_at IS NULL AND p.deleted_at IS NULL"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return None
    found: list[AgentSession] = []
    for thread_id, workspace_root, title, created_at, updated_at, item_count in rows:
        if not isinstance(workspace_root, str) or not workspace_root:
            continue
        start = _iso_epoch(created_at)
        end = _iso_epoch(updated_at) or start
        if start is None or end is None:
            continue
        prompt = one_line_prompt(title) if isinstance(title, str) and title.strip() else None
        found.append(
            AgentSession(
                id=str(thread_id),
                provider="t3",
                start=start,
                end=max(start, end),
                duration_s=max(0.0, end - start),
                first_prompt=prompt,
                cwd=workspace_root,
                message_count=int(item_count or 0),
                transcript_path=str(db_path),
            )
        )
    return found


def t3_sessions_for_project(
    db_path: Path, project_path: Path, *, index: AgentSessionIndex = DEFAULT_INDEX
) -> list[AgentSession]:
    """T3 Code threads from `statev2.sqlite` belonging to `project_path` (excluding deleted threads)."""
    inside = _inside(project_path)
    found = [s for s in index.t3_all(db_path) if s.cwd is not None and inside(s.cwd)]
    return sorted(found, key=lambda s: (-s.end, s.id))


def sessions_for_project(
    sources: SessionSources, project_path: Path, *, index: AgentSessionIndex = DEFAULT_INDEX
) -> list[AgentSession]:
    """All discovered sessions for `project_path` across every supported provider, latest activity first."""
    combined = [
        *claude_sessions.sessions_for_project(sources.claude_projects_dir, project_path, index=index.claude),
        *codex_sessions_for_project(sources.codex_sessions_dir, project_path, index=index),
        *grok_sessions_for_project(sources.grok_sessions_dir, project_path, index=index),
        *opencode_sessions_for_project(sources.opencode_db_path, project_path, index=index),
        *t3_sessions_for_project(sources.t3_state_db_path, project_path, index=index),
    ]
    return sorted(combined, key=lambda session: (-session.end, session.provider, session.id))


# --- running processes ---


def _executable_stem(name: str) -> str:
    return name.lower().removesuffix(".exe")


def detect_agent_provider(name: str, cmdline: Sequence[str]) -> SessionProvider | None:
    """Identify the coding-agent provider for a process, or None when it is unrelated."""
    stem = _executable_stem(name)
    direct = _DIRECT_EXECUTABLES.get(stem)
    if direct is not None:
        return direct
    if stem not in _LAUNCHERS:
        return None
    normalized = [argument.replace("\\", "/") for argument in cmdline]
    if any(CLAUDE_CODE_PACKAGE in arg for arg in normalized):
        return "claude"
    if any(CODEX_PACKAGE in arg for arg in normalized):
        return "codex"
    # Bare directory names are common words in paths, so only the script a launcher runs can name these two.
    scripts = [arg.lower().removesuffix(".exe") for arg in normalized if _is_script(arg)]
    if any(f"/{OPENCODE_PACKAGE}/" in arg or arg.endswith(f"/{OPENCODE_PACKAGE}") for arg in scripts):
        return "opencode"
    if any(T3_PACKAGE in arg or "/t3code/" in arg or "/t3-code/" in arg or arg.endswith("/t3") for arg in scripts):
        return "t3"
    return None


def _is_script(argument: str) -> bool:
    """Whether a launcher argument is a program: a script file, or an executable named like an agent."""
    name = argument.rsplit("/", 1)[-1].lower()
    return name.endswith(_SCRIPT_SUFFIXES) or name.removesuffix(".exe") in (OPENCODE_PACKAGE, "t3")


def _inspect(process: psutil.Process) -> AgentProcess | None:
    try:
        with process.oneshot():
            cmdline = process.cmdline()
            provider = detect_agent_provider(process.name(), cmdline)
            if provider is None:
                return None
            return AgentProcess(
                pid=process.pid,
                provider=provider,
                started_at=process.create_time(),
                cwd=process.cwd(),
            )
    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
        return None


def running_agent_processes() -> list[AgentProcess]:
    """Every running coding-agent process whose working directory is readable, by pid."""
    candidates = {*_DIRECT_EXECUTABLES, *_LAUNCHERS}
    found = (
        _inspect(process)
        for process in psutil.process_iter(["name"])
        if _executable_stem(process.info["name"] or "") in candidates
    )
    return sorted((process for process in found if process is not None), key=lambda process: process.pid)


def processes_inside(processes: Iterable[AgentProcess], project_path: Path) -> list[AgentProcess]:
    """The processes whose working directory is `project_path` or a subdirectory of it."""
    return [process for process in processes if path_is_within(process.cwd, project_path)]


def active_agent_processes(project_path: Path) -> list[AgentProcess]:
    """Running coding-agent processes whose working directory lies inside `project_path`."""
    return processes_inside(running_agent_processes(), project_path)


def agent_facts(sessions: Sequence[AgentSession], active_processes: Sequence[AgentProcess]) -> AgentFacts:
    """Overview facts contributed to a project's summary."""
    return AgentFacts(
        active=bool(active_processes),
        session_count=len(sessions),
        last_session_at=max((session.end for session in sessions), default=None),
    )


__all__ = [
    "CLAUDE_CODE_PACKAGE",
    "MAX_PROMPT_CHARS",
    "AgentProcess",
    "AgentSession",
    "AgentSessionIndex",
    "SessionProvider",
    "SessionSources",
    "active_agent_processes",
    "agent_facts",
    "codex_sessions_for_project",
    "default_codex_sessions_dir",
    "default_grok_sessions_dir",
    "default_opencode_db_path",
    "default_t3_state_db_path",
    "detect_agent_provider",
    "grok_sessions_for_project",
    "opencode_sessions_for_project",
    "processes_inside",
    "resolve_sources",
    "running_agent_processes",
    "sessions_for_project",
    "t3_sessions_for_project",
]
