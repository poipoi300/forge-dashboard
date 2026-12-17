"""Multi-provider session and process insight across Claude, Codex, Grok, OpenCode, and T3."""

import ast
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote

import psutil
import pytest

from forge_dashboard.domain import agent_sessions, claude_sessions
from forge_dashboard.domain.agent_sessions import (
    AgentProcess,
    AgentSession,
    AgentSessionIndex,
    SessionSources,
    active_agent_processes,
    agent_facts,
    codex_sessions_for_project,
    detect_agent_provider,
    grok_sessions_for_project,
    opencode_sessions_for_project,
    processes_inside,
    resolve_sources,
    running_agent_processes,
    sessions_for_project,
    t3_sessions_for_project,
)
from forge_dashboard.domain.claude_sessions import encode_project_path
from forge_dashboard.domain.session_models import MAX_PROMPT_CHARS, one_line_prompt
from forge_dashboard.process.ports import path_is_within


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "work" / "My App"
    path.mkdir(parents=True)
    return path


def _write_codex_rollout(path: Path, session_id: str, cwd: Path, prompt: str, *, include_wrapper: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = [
        {
            "timestamp": "2026-11-20T10:00:00.000Z",
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": str(cwd), "timestamp": "2026-11-20T10:00:00.000Z"},
        }
    ]
    if include_wrapper:
        records.append(
            {
                "timestamp": "2026-11-20T10:00:01.000Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /repo\n\nrules"}],
                },
            }
        )
    records.extend(
        [
            {
                "timestamp": "2026-11-20T10:01:00.000Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]},
            },
            {
                "timestamp": "2026-11-20T10:04:00.000Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
            },
        ]
    )
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _write_opencode_db(
    db_path: Path, rows: list[tuple[str, str, str, int, int, int, int | None]], *, wal: bool = False
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                directory TEXT NOT NULL,
                title TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                time_archived INTEGER
            );
            CREATE TABLE message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL
            );
            """
        )
        for sid, directory, title, created_ms, updated_ms, msg_count, archived in rows:
            conn.execute(
                "INSERT INTO session VALUES (?,?,?,?,?,?)",
                (sid, directory, title, created_ms, updated_ms, archived),
            )
            for idx in range(msg_count):
                conn.execute("INSERT INTO message VALUES (?,?)", (f"{sid}-m{idx}", sid))
        conn.commit()


def _write_t3_db(
    db_path: Path, rows: list[tuple[str, str, str, str, str, int, str | None]], *, wal: bool = False
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE projection_projects (
                project_id TEXT PRIMARY KEY,
                workspace_root TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_thread_item_counts (
                thread_id TEXT PRIMARY KEY,
                item_count INTEGER NOT NULL
            );
            """
        )
        seen_projects: set[str] = set()
        for tid, workspace_root, title, created_at, updated_at, count, deleted_at in rows:
            pid = f"p-{abs(hash(workspace_root))}"
            if pid not in seen_projects:
                conn.execute("INSERT INTO projection_projects VALUES (?,?,NULL)", (pid, workspace_root))
                seen_projects.add(pid)
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
                (tid, pid, title, created_at, updated_at, deleted_at),
            )
            conn.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES (?,?)", (tid, count))
        conn.commit()


def test_default_paths_respect_provider_environment_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cl"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "gk"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))

    sources = resolve_sources()
    assert sources == SessionSources(
        claude_projects_dir=tmp_path / "cl" / "projects",
        codex_sessions_dir=tmp_path / "cx" / "sessions",
        grok_sessions_dir=tmp_path / "gk" / "sessions",
        opencode_db_path=tmp_path / "xdg" / "opencode" / "opencode.db",
        t3_state_db_path=tmp_path / "t3" / "userdata" / "statev2.sqlite",
    )


def test_codex_reader_skips_instruction_wrappers_and_revalidates_populated_rollout(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_dir = tmp_path / "codex" / "sessions"
    other = tmp_path / "work" / "Other"
    other.mkdir()
    rollout = codex_dir / "2026" / "11" / "20" / "rollout-1.jsonl"
    _write_codex_rollout(rollout, "cx-1", project / "sub", "Fix the retry loop\nmore details")
    _write_codex_rollout(codex_dir / "2026" / "11" / "20" / "rollout-other.jsonl", "cx-2", other, "Unrelated")

    # R14: a rollout scanned before line 1 is written becomes visible once populated on the same index.
    late = codex_dir / "2026" / "11" / "20" / "rollout-late.jsonl"
    late.write_text("", encoding="utf-8")

    index = AgentSessionIndex()
    [found] = codex_sessions_for_project(codex_dir, project, index=index)
    assert (found.id, found.provider, found.first_prompt, found.message_count, found.duration_s) == (
        "cx-1",
        "codex",
        "Fix the retry loop",
        3,
        240.0,
    )
    assert codex_sessions_for_project(codex_dir, project, index=index)[0] is found

    _write_codex_rollout(late, "cx-late", project, "Late arrival", include_wrapper=False)
    ids = {session.id for session in codex_sessions_for_project(codex_dir, project, index=index)}
    assert ids == {"cx-1", "cx-late"}

    parsed_paths: list[Path] = []
    original_parse = agent_sessions._parse_codex_file

    def spy_parse(path: Path) -> agent_sessions.AgentSession | None:
        parsed_paths.append(path)
        return original_parse(path)

    fresh = AgentSessionIndex()
    monkeypatch.setattr(agent_sessions, "_parse_codex_file", spy_parse)
    codex_sessions_for_project(codex_dir, project, index=fresh)
    assert set(parsed_paths) == {rollout, late}
    rollout.unlink()
    late.unlink()
    assert codex_sessions_for_project(codex_dir, project, index=index) == []


def test_grok_reader_decodes_workspace_dirs_and_nanosecond_timestamps(tmp_path: Path, project: Path) -> None:
    grok_dir = tmp_path / "grok" / "sessions"
    encoded = quote(str(project), safe="")
    session_dir = grok_dir / encoded / "gk-1"
    session_dir.mkdir(parents=True)
    (session_dir / "chat_history.jsonl").write_text("{}\n", encoding="utf-8")
    (session_dir / "summary.json").write_text(
        json.dumps(
            {
                "created_at": "2026-11-21T07:22:31.886252222Z",
                "updated_at": "2026-11-21T07:23:31.886252222Z",
                "num_chat_messages": 6,
                "generated_title": "Audit parser edge cases",
            }
        ),
        encoding="utf-8",
    )
    bad = grok_dir / encoded / "gk-bad"
    bad.mkdir(parents=True)
    (bad / "summary.json").write_text("{corrupt", encoding="utf-8")

    index = AgentSessionIndex()
    [found] = grok_sessions_for_project(grok_dir, project, index=index)
    assert (found.id, found.provider, found.first_prompt, found.message_count, found.duration_s) == (
        "gk-1",
        "grok",
        "Audit parser edge cases",
        6,
        60.0,
    )
    assert found.transcript_path.endswith("chat_history.jsonl")
    assert grok_sessions_for_project(grok_dir, project, index=index)[0] is found


def test_opencode_and_t3_sqlite_readers_leave_closed_wal_source_dirs_untouched(tmp_path: Path, project: Path) -> None:
    other = tmp_path / "work" / "Other"
    other.mkdir()
    oc_dir = tmp_path / "oc_store"
    oc_db = oc_dir / "opencode.db"
    _write_opencode_db(
        oc_db,
        [
            ("ses-1", str(project), "Verify strip mode", 1_795_000_000_000, 1_795_000_120_000, 4, None),
            ("ses-archived", str(project), "Archived", 1_795_000_000_000, 1_795_000_010_000, 2, 1_795_000_020_000),
            ("ses-other", str(other), "Other", 1_795_000_000_000, 1_795_000_010_000, 2, None),
        ],
        wal=True,
    )
    before_oc = set(oc_dir.iterdir())
    index = AgentSessionIndex()
    [oc] = opencode_sessions_for_project(oc_db, project, index=index)
    # R13: reading a closed WAL-mode database must not create -wal/-shm sidecars in the source directory.
    assert set(oc_dir.iterdir()) == before_oc
    assert (oc.id, oc.provider, oc.first_prompt, oc.message_count, oc.duration_s) == (
        "ses-1",
        "opencode",
        "Verify strip mode",
        4,
        120.0,
    )

    t3_dir = tmp_path / "t3_store"
    t3_db = t3_dir / "statev2.sqlite"
    _write_t3_db(
        t3_db,
        [
            (
                "thr-1",
                str(project),
                "Multi-provider adapters",
                "2026-11-28T10:00:00Z",
                "2026-11-28T10:05:00Z",
                12,
                None,
            ),
            (
                "thr-del",
                str(project),
                "Deleted",
                "2026-11-28T09:00:00Z",
                "2026-11-28T09:05:00Z",
                2,
                "2026-11-28T09:10:00Z",
            ),
            ("thr-other", str(other), "Elsewhere", "2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z", 3, None),
        ],
        wal=True,
    )
    before_t3 = set(t3_dir.iterdir())
    [t3] = t3_sessions_for_project(t3_db, project, index=index)
    assert set(t3_dir.iterdir()) == before_t3
    assert (t3.id, t3.provider, t3.first_prompt, t3.message_count, t3.duration_s) == (
        "thr-1",
        "t3",
        "Multi-provider adapters",
        12,
        300.0,
    )

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_text("not sqlite", encoding="utf-8")
    assert opencode_sessions_for_project(corrupt, project, index=index) == []
    assert t3_sessions_for_project(corrupt, project, index=index) == []


def test_transient_sqlite_snapshot_failure_is_not_cached_as_empty(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge_dashboard.domain import agent_sessions

    oc_db = tmp_path / "opencode.db"
    _write_opencode_db(oc_db, [("ses-retry", str(project), "Retry me", 1_795_000_000_000, 1_795_000_010_000, 1, None)])
    t3_db = tmp_path / "statev2.sqlite"
    _write_t3_db(
        t3_db, [("thr-retry", str(project), "Retry T3", "2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z", 1, None)]
    )

    real_open = agent_sessions._open_sqlite_snapshot
    failed_once: set[Path] = set()

    @contextmanager
    def flaky_open(path: Path) -> Iterator[sqlite3.Connection]:
        if path not in failed_once:
            failed_once.add(path)
            raise OSError("transient copy failure")
        with real_open(path) as conn:
            yield conn

    monkeypatch.setattr(agent_sessions, "_open_sqlite_snapshot", flaky_open)
    index = AgentSessionIndex()
    # R19: first read fails transiently, second read on the SAME unchanged DB and index succeeds.
    assert opencode_sessions_for_project(oc_db, project, index=index) == []
    assert [s.id for s in opencode_sessions_for_project(oc_db, project, index=index)] == ["ses-retry"]
    assert t3_sessions_for_project(t3_db, project, index=index) == []
    assert [s.id for s in t3_sessions_for_project(t3_db, project, index=index)] == ["thr-retry"]


def test_unchanged_sqlite_stores_are_read_once_and_reread_after_they_change(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    oc_db = tmp_path / "opencode.db"
    _write_opencode_db(oc_db, [("ses-1", str(project), "First", 1_795_000_000_000, 1_795_000_010_000, 1, None)])
    t3_db = tmp_path / "statev2.sqlite"
    _write_t3_db(t3_db, [("thr-1", str(project), "First", "2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z", 1, None)])
    reads: list[str] = []
    read_opencode, read_t3 = agent_sessions._read_opencode_db, agent_sessions._read_t3_db

    def spy_opencode(path: Path) -> list[agent_sessions.AgentSession] | None:
        reads.append("opencode")
        return read_opencode(path)

    def spy_t3(path: Path) -> list[agent_sessions.AgentSession] | None:
        reads.append("t3")
        return read_t3(path)

    monkeypatch.setattr(agent_sessions, "_read_opencode_db", spy_opencode)
    monkeypatch.setattr(agent_sessions, "_read_t3_db", spy_t3)
    index = AgentSessionIndex()
    for _ in range(3):
        assert [s.id for s in opencode_sessions_for_project(oc_db, project, index=index)] == ["ses-1"]
        assert [s.id for s in t3_sessions_for_project(t3_db, project, index=index)] == ["thr-1"]
    assert reads == ["opencode", "t3"]

    # A later write grows each file, so the next scan reads it again and sees the new row.
    long_title = "Second " + "x" * 8192
    with closing(sqlite3.connect(oc_db)) as conn:
        conn.execute(
            "INSERT INTO session VALUES (?,?,?,?,?,NULL)",
            ("ses-2", str(project), long_title, 1_795_000_100_000, 1_795_000_110_000),
        )
        conn.execute("INSERT INTO message VALUES ('ses-2-m0', 'ses-2')")
        conn.commit()
    with closing(sqlite3.connect(t3_db)) as conn:
        [(project_id,)] = conn.execute("SELECT project_id FROM projection_projects").fetchall()
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,NULL)",
            ("thr-2", project_id, long_title, "2026-11-28T11:00:00Z", "2026-11-28T11:05:00Z"),
        )
        conn.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES ('thr-2', 1)")
        conn.commit()
    assert [s.id for s in opencode_sessions_for_project(oc_db, project, index=index)] == ["ses-2", "ses-1"]
    assert [s.id for s in t3_sessions_for_project(t3_db, project, index=index)] == ["thr-2", "thr-1"]
    assert reads == ["opencode", "t3", "opencode", "t3"]


def test_combined_sessions_merge_every_provider_newest_first(tmp_path: Path, project: Path) -> None:
    claude_dir = tmp_path / "claude"
    exact = claude_dir / encode_project_path(project)
    exact.mkdir(parents=True)
    (exact / "cl-1.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-11-20T09:00:00Z",
                "cwd": str(project),
                "message": {"role": "user", "content": "Claude work"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    codex_dir = tmp_path / "codex"
    _write_codex_rollout(codex_dir / "rollout.jsonl", "cx-1", project, "Codex work", include_wrapper=False)
    grok_dir = tmp_path / "grok"
    grok_session = grok_dir / quote(str(project), safe="") / "gk-1"
    grok_session.mkdir(parents=True)
    (grok_session / "summary.json").write_text(
        json.dumps(
            {
                "created_at": "2026-11-26T10:00:00Z",
                "updated_at": "2026-11-26T10:05:00Z",
                "generated_title": "Grok work",
                "num_chat_messages": 3,
            }
        ),
        encoding="utf-8",
    )
    opencode_db = tmp_path / "opencode.db"
    _write_opencode_db(
        opencode_db,
        [("oc-1", str(project), "OpenCode work", 1_795_600_000_000, 1_795_600_300_000, 2, None)],
    )
    t3_db = tmp_path / "t3.sqlite"
    _write_t3_db(
        t3_db,
        [("thr-1", str(project), "T3 work", "2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z", 5, None)],
    )

    sources = SessionSources(
        claude_projects_dir=claude_dir,
        codex_sessions_dir=codex_dir,
        grok_sessions_dir=grok_dir,
        opencode_db_path=opencode_db,
        t3_state_db_path=t3_db,
    )
    found = sessions_for_project(sources, project, index=AgentSessionIndex())
    assert [(s.provider, s.id) for s in found] == [
        ("t3", "thr-1"),
        ("grok", "gk-1"),
        ("opencode", "oc-1"),
        ("codex", "cx-1"),
        ("claude", "cl-1"),
    ]


def test_a_project_scan_resolves_each_session_directory_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, project: Path
) -> None:
    other = tmp_path / "work" / "other"
    other.mkdir()
    codex_dir = tmp_path / "codex"
    opencode_db = tmp_path / "opencode.db"
    t3_db = tmp_path / "t3.sqlite"
    for idx in range(6):
        cwd = project if idx % 2 else other
        _write_codex_rollout(codex_dir / f"rollout-{idx}.jsonl", f"cx-{idx}", cwd, "work", include_wrapper=False)
    _write_opencode_db(
        opencode_db, [(f"oc-{idx}", str(project if idx % 2 else other), "work", 1, 2, 1, None) for idx in range(6)]
    )
    _write_t3_db(
        t3_db,
        [
            (
                f"thr-{idx}",
                str(project if idx % 2 else other),
                "work",
                "2026-11-28T10:00:00Z",
                "2026-11-28T10:05:00Z",
                1,
                None,
            )
            for idx in range(6)
        ],
    )
    checked: list[str] = []

    def counting(candidate: str, root: Path) -> bool:
        checked.append(candidate)
        return path_is_within(candidate, root)

    monkeypatch.setattr("forge_dashboard.domain.agent_sessions.path_is_within", counting)
    index = AgentSessionIndex()

    for scan, store in (
        (agent_sessions.codex_sessions_for_project, codex_dir),
        (agent_sessions.opencode_sessions_for_project, opencode_db),
        (agent_sessions.t3_sessions_for_project, t3_db),
    ):
        checked.clear()
        assert len(scan(store, project, index=index)) == 3
        assert sorted(checked) == sorted([str(other), str(project)])


@pytest.mark.parametrize(
    ("name", "cmdline", "expected"),
    [
        ("claude", ["claude", "-p"], "claude"),
        ("claude.exe", [], "claude"),
        ("Claude.EXE", ["claude.exe", "-p", "hi"], "claude"),
        ("codex.exe", ["codex.exe", "exec"], "codex"),
        ("grok", ["grok"], "grok"),
        ("opencode", ["opencode", "run"], "opencode"),
        ("t3", ["t3", "thread", "start", ".", "-"], "t3"),
        ("t3code", ["t3code"], "t3"),
        ("node", ["node", "/usr/lib/@anthropic-ai/claude-code/cli.js"], "claude"),
        ("node.exe", ["node", r"C:\npm\node_modules\@anthropic-ai\claude-code\cli.js"], "claude"),
        ("bun", ["bun", "/x/@anthropic-ai/claude-code/cli.js"], "claude"),
        ("node", ["node", "/opt/@openai/codex/bin/codex.js"], "codex"),
        ("bun", ["bun", "/home/u/.opencode/opencode/index.js"], "opencode"),
        ("bun", ["bun", r"C:\Tools\opencode.exe"], "opencode"),
        ("node", ["node", "/opt/t3code/apps/server/dist/bin.mjs", "thread", "start"], "t3"),
        ("electron", ["electron", "/opt/@t3tools/app/main.js"], "t3"),
        ("electron", ["electron", "/opt/other-app/main.js"], None),
        ("node.exe", ["node", "npx-cli.js", "@agentclientprotocol/claude-agent-acp@latest"], None),
        ("node", ["node", "server.js", "--root", "/home/dev/opencode/web"], None),
        ("bun", ["bun", "test", "/home/dev/t3-code/demo"], None),
        ("node", ["node", "vite.js"], None),
        ("python", ["python", "codex"], None),
        ("python.exe", ["python", "claude"], None),
        ("claude-helper.exe", [], None),
    ],
)
def test_detect_agent_provider_recognises_all_supported_agents_including_t3(
    name: str, cmdline: list[str], expected: str | None
) -> None:
    assert detect_agent_provider(name, cmdline) == expected


class _FakeProcess:
    def __init__(
        self,
        pid: int,
        name: str,
        cmdline: list[str],
        cwd: str | Exception,
        create_time: float | Exception = 100.0,
    ) -> None:
        self.pid = pid
        self.info = {"pid": pid, "name": name}
        self._name = name
        self._cmdline = cmdline
        self._cwd = cwd
        self._create_time = create_time

    @contextmanager
    def oneshot(self) -> Iterator[None]:
        yield

    def name(self) -> str:
        return self._name

    def cmdline(self) -> list[str]:
        return self._cmdline

    def create_time(self) -> float:
        if isinstance(self._create_time, Exception):
            raise self._create_time
        return self._create_time

    def cwd(self) -> str:
        if isinstance(self._cwd, Exception):
            raise self._cwd
        return self._cwd


def test_running_and_active_agent_processes_tag_t3_and_omit_raw_argv(
    monkeypatch: pytest.MonkeyPatch, project: Path
) -> None:
    # R5 & R10: detect all providers including T3, and never publish raw argv (secrets like -p or -c token=...).
    table = [
        _FakeProcess(12, "codex", ["codex", "-c", "token=supersecret", "exec"], str(project)),
        _FakeProcess(5, "grok", ["grok", "-p"], str(project / "src")),
        _FakeProcess(8, "t3", ["t3", "thread", "start", ".", "-"], str(project)),
        _FakeProcess(15, "opencode", ["opencode", "run", "-p", "basic-auth-pw"], str(project)),
        _FakeProcess(18, "node.exe", ["node", r"C:\npm\@anthropic-ai\claude-code\cli.js"], str(project / "src"), 250.0),
        _FakeProcess(20, "claude", ["claude"], str(project.parent / "Other")),
        _FakeProcess(30, "opencode", ["opencode"], psutil.AccessDenied(pid=30)),
        _FakeProcess(31, "claude.exe", ["claude.exe"], str(project), psutil.NoSuchProcess(pid=31)),
        _FakeProcess(32, "claude.exe", ["claude.exe"], OSError("only part of a ReadProcessMemory")),
        _FakeProcess(40, "node", ["node", "server.js"], str(project)),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(table))

    all_running = running_agent_processes()
    assert [(p.pid, p.provider) for p in all_running] == [
        (5, "grok"),
        (8, "t3"),
        (12, "codex"),
        (15, "opencode"),
        (18, "claude"),
        (20, "claude"),
    ]
    assert "cmdline" not in AgentProcess.model_fields
    dumped = json.dumps([p.model_dump() for p in all_running])
    assert "supersecret" not in dumped and "basic-auth-pw" not in dumped

    inside = active_agent_processes(project)
    assert [(p.pid, p.provider) for p in inside] == [
        (5, "grok"),
        (8, "t3"),
        (12, "codex"),
        (15, "opencode"),
        (18, "claude"),
    ]
    assert [(p.pid, p.provider) for p in processes_inside(all_running, project / "src")] == [
        (5, "grok"),
        (18, "claude"),
    ]
    assert active_agent_processes(project.parent / "nothing-here") == []
    assert agent_facts([], inside).active is True


def test_agent_facts_summarise_sessions_and_processes(project: Path) -> None:
    session = AgentSession(
        id="s",
        provider="claude",
        start=1.0,
        end=50.0,
        duration_s=49.0,
        first_prompt=None,
        cwd=None,
        message_count=2,
        transcript_path="t",
    )
    later = session.model_copy(update={"id": "later", "provider": "codex", "end": 90.0})
    running = AgentProcess(pid=1, provider="claude", started_at=1.0, cwd=str(project))
    facts = agent_facts([session, later], [running])
    assert (facts.active, facts.last_session_at, facts.session_count) == (True, 90.0, 2)
    quiet = agent_facts([], [])
    assert (quiet.active, quiet.last_session_at, quiet.session_count) == (False, None, 0)


def test_only_agent_sessions_scans_agent_processes_and_providers_declares_provider_literals() -> None:
    src_root = Path(__file__).resolve().parents[1] / "src" / "forge_dashboard"
    provider_names = {"claude", "codex", "grok", "opencode", "t3"}
    all_provider_literals = {*provider_names, "custom"}
    process_iter_files: set[str] = set()
    provider_literal_files: set[str] = set()
    providers_literal_counts: dict[str, int] = {}

    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "process_iter")
                or (isinstance(node.func, ast.Name) and node.func.id == "process_iter")
            ):
                process_iter_files.add(rel)
            if isinstance(node, ast.Subscript) and (
                (isinstance(node.value, ast.Name) and node.value.id == "Literal")
                or (isinstance(node.value, ast.Attribute) and node.value.attr == "Literal")
            ):
                slice_nodes = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
                values = [
                    elt.value for elt in slice_nodes if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                ]
                if set(values) & provider_names:
                    provider_literal_files.add(rel)
                if rel == "domain/providers.py":
                    for value in values:
                        if value in all_provider_literals:
                            providers_literal_counts[value] = providers_literal_counts.get(value, 0) + 1

    assert process_iter_files == {"domain/agent_sessions.py", "process/ports.py"}
    assert provider_literal_files == {"domain/providers.py"}
    assert providers_literal_counts == dict.fromkeys(all_provider_literals, 1)
    for removed in ("running_claude_processes", "active_claude_processes", "is_claude_process", "redact_cmdline"):
        assert not hasattr(claude_sessions, removed)
    assert AgentSession.__name__ == "AgentSession"
    assert one_line_prompt("   \n\t  ") is None


def test_session_prompts_never_show_secrets(tmp_path: Path, project: Path) -> None:
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
    codex_dir = tmp_path / "codex" / "sessions"
    prompt = f"Use token {token} and password=hunter2hunter2 to push"
    _write_codex_rollout(codex_dir / "2026" / "11" / "20" / "rollout-s.jsonl", "cx-s", project, prompt)
    [found] = codex_sessions_for_project(codex_dir, project, index=AgentSessionIndex())
    assert found.first_prompt == "Use token [REDACTED] and password=[REDACTED] to push"
    # Redaction runs before truncation, so a secret cut at the limit leaves no prefix behind.
    straddling = one_line_prompt("x" * (MAX_PROMPT_CHARS - 10) + " " + token)
    assert straddling is not None and "ghp_" not in straddling and len(straddling) == MAX_PROMPT_CHARS


def test_sqlite_insight_reads_closed_and_active_wal_without_copying_db(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R25: neither idle WAL stores nor live `-wal`+`-shm` stores should trigger full-DB copies.
    db_path = tmp_path / "t3-state.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT, deleted_at TEXT)")
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_threads "
            "(thread_id TEXT, project_id TEXT, title TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        conn.execute("CREATE TABLE orchestration_v2_projection_thread_item_counts (thread_id TEXT, item_count INTEGER)")
        conn.execute("INSERT INTO projection_projects VALUES ('p1', ?, NULL)", (str(project),))
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES "
            "('t1', 'p1', 'Idle row', '2026-11-28T10:00:00Z', '2026-11-28T10:05:00Z', NULL)"
        )
        conn.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES ('t1', 3)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    def forbid_copy(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("shutil.copy2 must not run for idle or active WAL databases")

    with monkeypatch.context() as scoped:
        scoped.setattr("shutil.copy2", forbid_copy)
        before_entries = sorted(p.name for p in tmp_path.iterdir())
        idx = AgentSessionIndex()
        idle_found = t3_sessions_for_project(db_path, project, index=idx)
        assert [s.id for s in idle_found] == ["t1"]
        assert sorted(p.name for p in tmp_path.iterdir()) == before_entries

        # Open an active WAL writer (`-wal` + `-shm` present) and verify zero-copy read sees the live commit.
        writer = sqlite3.connect(db_path)
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES "
                "('t2', 'p1', 'Live WAL row', '2026-11-28T11:00:00Z', '2026-11-28T11:10:00Z', NULL)"
            )
            writer.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES ('t2', 5)")
            writer.commit()
            assert Path(f"{db_path}-wal").stat().st_size > 0 and Path(f"{db_path}-shm").is_file()
            live_found = t3_sessions_for_project(db_path, project, index=idx)
            assert [s.id for s in live_found] == ["t2", "t1"]
        finally:
            writer.close()

    # Orphan non-empty `-wal` without `-shm`: copies into a temp dir when within limit, keeping source dir untouched.
    orphan_dir = tmp_path / "orphan-wal"
    orphan_dir.mkdir()
    orphan_db = orphan_dir / "t3-state.sqlite"
    writer2 = sqlite3.connect(orphan_db)
    try:
        writer2.execute("PRAGMA journal_mode=WAL")
        writer2.execute("PRAGMA wal_autocheckpoint=0")
        writer2.execute("CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT, deleted_at TEXT)")
        writer2.execute(
            "CREATE TABLE orchestration_v2_projection_threads "
            "(thread_id TEXT, project_id TEXT, title TEXT, created_at TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        writer2.execute(
            "CREATE TABLE orchestration_v2_projection_thread_item_counts (thread_id TEXT, item_count INTEGER)"
        )
        writer2.execute("INSERT INTO projection_projects VALUES ('p1', ?, NULL)", (str(project),))
        writer2.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES "
            "('t1', 'p1', 'Base row', '2026-11-28T10:00:00Z', '2026-11-28T10:05:00Z', NULL)"
        )
        writer2.commit()
        writer2.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer2.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES "
            "('t3', 'p1', 'Orphan WAL row', '2026-11-28T12:00:00Z', '2026-11-28T12:05:00Z', NULL)"
        )
        writer2.commit()
        # Snapshot before closing: the last connection to close checkpoints `t3` into the main file.
        db_bytes = orphan_db.read_bytes()
        wal_bytes = Path(f"{orphan_db}-wal").read_bytes()
    finally:
        writer2.close()
    # Recreate an uncheckpointed orphan `-wal` (no `-shm` present) whose only copy of `t3` is the WAL.
    Path(f"{orphan_db}-shm").unlink(missing_ok=True)
    orphan_db.write_bytes(db_bytes)
    Path(f"{orphan_db}-wal").write_bytes(wal_bytes)
    orphan_before = sorted(p.name for p in orphan_dir.iterdir())
    orphan_found = t3_sessions_for_project(orphan_db, project, index=AgentSessionIndex())
    assert [s.id for s in orphan_found] == ["t3", "t1"]
    assert sorted(p.name for p in orphan_dir.iterdir()) == orphan_before
    assert orphan_db.read_bytes() == db_bytes and Path(f"{orphan_db}-wal").read_bytes() == wal_bytes

    # When the DB exceeds `_MAX_WAL_RECOVERY_COPY_BYTES`, orphan-WAL falls back to `immutable=1` without copying,
    # which reads the main file alone.
    monkeypatch.setattr("shutil.copy2", forbid_copy)
    for cap in (1, len(db_bytes)):  # the database alone, or with its WAL, exceeds the cap
        monkeypatch.setattr(agent_sessions, "_MAX_WAL_RECOVERY_COPY_BYTES", cap)
        oversized_found = t3_sessions_for_project(orphan_db, project, index=AgentSessionIndex())
        assert [s.id for s in oversized_found] == ["t1"]


def test_session_scanners_ignore_missing_stores_and_malformed_entries(tmp_path: Path, project: Path) -> None:
    # Missing DBs return empty cleanly.
    assert opencode_sessions_for_project(tmp_path / "missing-opencode.db", project, index=AgentSessionIndex()) == []
    assert t3_sessions_for_project(tmp_path / "missing-t3.sqlite", project, index=AgentSessionIndex()) == []

    # Grok scanner skips stray files, non-matching workspaces, malformed JSON, and zero-message summaries.
    grok_dir = tmp_path / "grok-edge"
    grok_dir.mkdir()
    (grok_dir / "not-a-dir.txt").write_text("x", encoding="utf-8")
    ws = grok_dir / quote(str(project), safe="")
    ws.mkdir()
    (ws / "stray-file").write_text("x", encoding="utf-8")
    (ws / "empty-session").mkdir()
    bad_json = ws / "bad-json"
    bad_json.mkdir()
    (bad_json / "summary.json").write_text("{not-json", encoding="utf-8")
    not_obj = ws / "not-obj"
    not_obj.mkdir()
    (not_obj / "summary.json").write_text("[]", encoding="utf-8")
    zero_msgs = ws / "zero-msgs"
    zero_msgs.mkdir()
    (zero_msgs / "summary.json").write_text(
        json.dumps({"created_at": "2026-11-28T10:00:00Z", "num_chat_messages": 0}), encoding="utf-8"
    )
    elsewhere = grok_dir / quote(str(tmp_path / "work" / "Elsewhere"), safe="") / "valid-elsewhere"
    elsewhere.mkdir(parents=True)
    (elsewhere / "summary.json").write_text(
        json.dumps({"created_at": "2026-11-28T10:00:00Z", "num_chat_messages": 3}), encoding="utf-8"
    )
    assert grok_sessions_for_project(grok_dir, project, index=AgentSessionIndex()) == []

    # Codex scanner skips malformed lines and sessions with no valid timestamps or cwd.
    codex_dir = tmp_path / "codex-edge"
    codex_dir.mkdir()
    bad_rollout = codex_dir / "bad.jsonl"
    bad_rollout.write_text(
        "not-json\n"
        + json.dumps({"type": "session_meta", "payload": {"cwd": str(project)}})
        + "\n"
        + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "hi"}})
        + "\n",
        encoding="utf-8",
    )
    assert codex_sessions_for_project(codex_dir, project, index=AgentSessionIndex()) == []

    # Once a rollout opens with a valid `session_meta`, malformed lines after it are skipped, not fatal.
    inner_dir = tmp_path / "codex-inner"
    inner = inner_dir / "rollout-inner.jsonl"
    _write_codex_rollout(inner, "cx-inner", project, "Survive bad lines", include_wrapper=False)
    meta, *rest = inner.read_text(encoding="utf-8").splitlines()
    junk = ["not-json", "[]", json.dumps({"type": "response_item", "payload": "not-an-object"}), "\xff"]
    inner.write_text("\n".join([meta, *junk, *rest]) + "\n", encoding="utf-8")
    [survivor] = codex_sessions_for_project(inner_dir, project, index=AgentSessionIndex())
    assert (survivor.id, survivor.first_prompt, survivor.message_count) == ("cx-inner", "Survive bad lines", 2)


def test_codex_prompt_skips_inline_wrapper_and_drops_boilerplate_stubs(tmp_path: Path, project: Path) -> None:
    codex_dir = tmp_path / "codex-wrappers"
    codex_dir.mkdir()
    real = codex_dir / "real.jsonl"
    real.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-11-28T10:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "cx-real", "cwd": str(project)},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-28T10:00:05Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "<environment_context>cwd</environment_context>"},
                                {"type": "input_text", "text": "Fix the failing parser test"},
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    stub = codex_dir / "stub.jsonl"
    stub.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-11-28T10:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "cx-stub", "cwd": str(project)},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-28T10:00:05Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "<environment_context>only</environment_context>"}
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    [found] = codex_sessions_for_project(codex_dir, project, index=AgentSessionIndex())
    assert (found.id, found.first_prompt) == ("cx-real", "Fix the failing parser test")


def test_session_caches_invalidate_on_file_wal_shm_and_history_changes(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = AgentSessionIndex()

    # Codex cache invalidates when the rollout grows.
    codex_dir = tmp_path / "codex-cache"
    rollout = codex_dir / "rollout.jsonl"
    _write_codex_rollout(rollout, "cx-grow", project, "Initial prompt", include_wrapper=False)
    [first_cx] = codex_sessions_for_project(codex_dir, project, index=index)
    assert first_cx.message_count == 2
    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "timestamp": "2026-11-28T10:10:00Z",
                    "type": "response_item",
                    "payload": {"type": "message", "role": "assistant", "content": "Follow-up"},
                }
            )
            + "\n"
        )
    [second_cx] = codex_sessions_for_project(codex_dir, project, index=index)
    assert second_cx.message_count == 3

    # Grok cache invalidates when summary.json updates or chat_history.jsonl appears.
    grok_dir = tmp_path / "grok-cache"
    session_dir = grok_dir / quote(str(project), safe="") / "gk-cache"
    session_dir.mkdir(parents=True)
    summary = session_dir / "summary.json"
    summary.write_text(
        json.dumps(
            {
                "created_at": "2026-11-28T10:00:00Z",
                "updated_at": "2026-11-28T10:01:00Z",
                "generated_title": "First title",
                "num_chat_messages": 2,
            }
        ),
        encoding="utf-8",
    )
    [first_gk] = grok_sessions_for_project(grok_dir, project, index=index)
    assert first_gk.message_count == 2 and first_gk.transcript_path == str(summary)
    summary.write_text(
        json.dumps(
            {
                "created_at": "2026-11-28T10:00:00Z",
                "updated_at": "2026-11-28T10:05:00Z",
                "generated_title": "Updated title",
                "num_chat_messages": 5,
            }
        ),
        encoding="utf-8",
    )
    history = session_dir / "chat_history.jsonl"
    history.write_text("{}\n", encoding="utf-8")
    [second_gk] = grok_sessions_for_project(grok_dir, project, index=index)
    assert second_gk.message_count == 5 and second_gk.transcript_path == str(history)

    # OpenCode cache invalidates on live -wal writes and retains cached rows on transient read failure.
    oc_db = tmp_path / "opencode-wal.db"
    _write_opencode_db(oc_db, [("oc-1", str(project), "First", 1_795_000_000_000, 1_795_000_010_000, 1, None)])
    with closing(sqlite3.connect(oc_db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert [s.id for s in opencode_sessions_for_project(oc_db, project, index=index)] == ["oc-1"]
    writer = sqlite3.connect(oc_db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO session VALUES (?,?,?,?,?,NULL)",
            ("oc-2", str(project), "WAL row", 1_795_000_050_000, 1_795_000_060_000),
        )
        writer.execute("INSERT INTO message VALUES ('oc-2-m0', 'oc-2')")
        writer.commit()
        assert [s.id for s in opencode_sessions_for_project(oc_db, project, index=index)] == ["oc-2", "oc-1"]
        with monkeypatch.context() as scoped:
            scoped.setattr(agent_sessions, "_read_opencode_db", lambda _p: None)
            # Touch WAL stamp by writing another row so the cache misses and hits the transient read failure.
            writer.execute(
                "INSERT INTO session VALUES (?,?,?,?,?,NULL)",
                ("oc-3", str(project), "Transient", 1_795_000_070_000, 1_795_000_080_000),
            )
            writer.commit()
            assert [s.id for s in opencode_sessions_for_project(oc_db, project, index=index)] == ["oc-2", "oc-1"]
    finally:
        writer.close()


def test_grok_scanner_tolerates_unreadable_directories(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grok_dir = tmp_path / "grok-err"
    ws = grok_dir / quote(str(project), safe="")
    ws.mkdir(parents=True)
    real_iterdir = Path.iterdir

    def denied(self: Path) -> Iterator[Path]:
        if self == ws:
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", denied)
    assert grok_sessions_for_project(grok_dir, project, index=AgentSessionIndex()) == []
