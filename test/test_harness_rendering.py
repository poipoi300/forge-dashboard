"""Harness adapters: argv/env/stdin rendering, tool-restriction enforcement, redaction, and normalization."""

import json
import time
from typing import get_args

import pytest
from pydantic import JsonValue, ValidationError

from forge_dashboard.domain import harness
from forge_dashboard.domain.agent_issue import AgentIssueReport
from forge_dashboard.domain.agent_sessions import AgentProcess, AgentSession
from forge_dashboard.domain.harness import (
    LEGACY_CLAUDE_COMMAND,
    HarnessConfig,
    RunKinds,
    RunKindSettings,
    TranscriptNormalizer,
)
from forge_dashboard.domain.providers import (
    PROVIDER_ROUTES,
    BuiltinProvider,
    HarnessProvider,
    ProviderRoute,
    SessionProvider,
    is_provider_route,
)
from forge_dashboard.services.agents import AgentRunRecord, AgentsConfig

LOOKS_LIKE_PLACEHOLDERS = "Rename {model} to {prompt_path}, keep {unknown} and {{braces}} as they are."


def test_placeholders_inside_values_are_not_re_substituted() -> None:
    config = HarnessConfig(
        command=["agent", "--file", "{prompt_path}", "--dir", "{cwd}"],
        stdin="{prompt}",
        model_args=["--model={model}"],
    )

    argv = harness.render_argv(
        config, RunKindSettings(model="haiku"), LOOKS_LIKE_PLACEHOLDERS, "/runs/{model}.md", cwd="/wt/{prompt_path}"
    )

    assert argv[:5] == ["agent", "--file", "/runs/{model}.md", "--dir", "/wt/{prompt_path}"]
    assert argv[5:6] == ["--model=haiku"]
    assert harness.render_stdin(config, LOOKS_LIKE_PLACEHOLDERS, "/runs/p.md") == LOOKS_LIKE_PLACEHOLDERS.encode()


def test_a_value_that_names_another_value_is_still_inserted_as_written() -> None:
    config = HarnessConfig(command=["agent", "--file", "{prompt_path}"], stdin="{prompt_path}|{prompt}")

    argv = harness.render_argv(config, RunKindSettings(), "{prompt_path}", "{prompt}")

    assert argv[:3] == ["agent", "--file", "{prompt}"]
    assert harness.render_stdin(config, "{prompt_path}", "{prompt}") == b"{prompt}|{prompt_path}"


def test_custom_templates_reject_dynamic_executables_and_prompt_in_argv() -> None:
    # R8: executable must remain static and prompt text must never be interpolated into argv.
    with pytest.raises(ValidationError, match="static"):
        HarnessConfig(provider="custom", command=["{cwd}/agent"])
    with pytest.raises(ValidationError, match="stdin or \\{prompt_path\\}"):
        HarnessConfig(provider="custom", command=["agent", "{prompt}"])
    with pytest.raises(ValidationError, match="stdin or \\{prompt_path\\}"):
        HarnessConfig(provider="custom", command=["agent"], model_args=["--note={prompt}"])


def test_braces_that_are_not_known_names_stay_in_a_template() -> None:
    config = HarnessConfig(stdin='{"task": "{prompt}", "extra": {unknown}, "empty": {}}')

    assert harness.render_stdin(config, "fix it", "/p") == b'{"task": "fix it", "extra": {unknown}, "empty": {}}'


def test_a_stored_config_that_still_names_an_output_mode_loads() -> None:
    config = HarnessConfig.model_validate({"output": "text", "command": ["agent"]})

    assert config.command == ["agent"]
    assert harness.effective_provider(config) == "custom"
    assert "output" not in HarnessConfig.model_json_schema()["properties"]


def test_legacy_config_migration_and_provider_validation() -> None:
    # R11: legacy saved default Claude argv migrates cleanly when switching provider.
    switched = HarnessConfig.model_validate({"provider": "codex", "command": list(LEGACY_CLAUDE_COMMAND)})
    assert switched.command == [] and harness.effective_provider(switched) == "codex"
    assert harness.executable_of(switched) == "codex"

    # R11: legacy config omitting `command` but customizing arg templates keeps those templates.
    custom_args = HarnessConfig(model_args=["-m", "{model}"])
    argv = harness.render_argv(custom_args, RunKindSettings(model="sonnet"), "go", "/p.md")
    assert argv[:7] == [*LEGACY_CLAUDE_COMMAND, "-m", "sonnet"]

    # R11: built-in non-claude provider cannot be paired with a divergent custom command.
    with pytest.raises(ValidationError, match="clear `command`"):
        HarnessConfig(provider="codex", command=["/opt/other-cli"])

    # R16: unhashable non-string provider raises ValidationError rather than TypeError.
    with pytest.raises(ValidationError):
        HarnessConfig.model_validate({"provider": ["codex"]})
    with pytest.raises(ValidationError):
        HarnessConfig.model_validate({"provider": {"name": "codex"}})


def test_claude_runs_with_customized_arg_templates_keep_tool_isolation() -> None:
    settings = RunKinds().update_deps.model_copy(update={"max_turns": 7})
    default = harness.render_argv(HarnessConfig(), settings, "go", "/p.md")
    custom = harness.render_argv(HarnessConfig(max_turns_args=["--max-turns={max_turns}"]), settings, "go", "/p.md")
    isolation = default[default.index("--setting-sources") : default.index("--tools") + 2]
    start = custom.index("--setting-sources")
    assert "--max-turns=7" in custom and custom[start : start + len(isolation)] == isolation
    unrestricted = harness.render_argv(
        HarnessConfig(max_turns_args=["--max-turns={max_turns}"]), RunKindSettings(), "go", "/p.md"
    )
    assert "--setting-sources" not in unrestricted and "--tools" not in unrestricted


@pytest.mark.parametrize("command", [[""], ["   ", "--flag"]])
def test_a_custom_command_needs_an_executable(command: list[str]) -> None:
    with pytest.raises(ValidationError, match="executable"):
        HarnessConfig(provider="custom", command=command)


@pytest.mark.parametrize("stdin", [None, ""])
def test_no_stdin_template_sends_nothing(stdin: str | None) -> None:
    assert harness.render_stdin(HarnessConfig(stdin=stdin), "prompt", "/p") is None


def test_issue_driven_runs_may_run_project_tools_but_not_arbitrary_commands() -> None:
    kinds = RunKinds()

    for settings in (kinds.delegate, kinds.update_deps):
        assert "Bash" not in settings.allowed_tools
        assert "Bash(uv run:*)" in settings.allowed_tools and "Bash(bun test:*)" in settings.allowed_tools
        assert not any(tool.startswith("Bash(git") for tool in settings.allowed_tools)
        assert {"WebFetch", "WebSearch"} <= set(settings.disallowed_tools)
    assert not any(tool.startswith("Bash") for tool in kinds.fork_sync.allowed_tools)


def test_executable_of_follows_custom_command_else_provider_default() -> None:
    assert harness.executable_of(HarnessConfig()) == "claude"
    assert harness.executable_of(HarnessConfig(provider="codex")) == "codex"
    assert harness.executable_of(HarnessConfig(provider="grok")) == "grok"
    assert harness.executable_of(HarnessConfig(provider="opencode")) == "opencode"
    assert harness.executable_of(HarnessConfig(provider="custom")) == ""
    assert harness.executable_of(HarnessConfig(provider="custom", command=["/opt/agent"])) == "/opt/agent"
    with pytest.raises(ValueError, match="non-empty"):
        harness.render_argv(HarnessConfig(provider="custom"), RunKindSettings(), "go", "/p.md")


def test_codex_adapter_maps_sandbox_and_refuses_unenforceable_tool_rules() -> None:
    config = HarnessConfig(provider="codex")
    plan = harness.render_argv(
        config,
        RunKindSettings(permission_mode="plan", model="gpt-6.2-sol", disallowed_tools=["WebSearch"]),
        "go",
        "/p.md",
        cwd="/wt/run-1",
    )
    assert plan == [
        "codex",
        "exec",
        "--json",
        "--ephemeral",
        "--sandbox",
        "read-only",
        "-C",
        "/wt/run-1",
        "-c",
        'web_search="disabled"',
        "--model",
        "gpt-6.2-sol",
        "-",
    ]
    full = harness.render_argv(config, RunKindSettings(permission_mode="bypassPermissions"), "go", "/p.md")
    assert full == ["codex", "exec", "--json", "--ephemeral", "--sandbox", "danger-full-access", "-"]
    assert harness.render_stdin(config, "go", "/p.md") == b"go"

    # R3: Codex fails closed when asked to enforce tool allowlists, Bash bans, or max_turns.
    with pytest.raises(ValueError, match="allowed_tools"):
        harness.render_argv(config, RunKindSettings(allowed_tools=["Read", "Edit"]), "go", "/p.md")
    with pytest.raises(ValueError, match="disallowed_tools"):
        harness.render_argv(config, RunKindSettings(disallowed_tools=["Bash"]), "go", "/p.md")
    with pytest.raises(ValueError, match="max_turns"):
        harness.render_argv(config, RunKindSettings(max_turns=5), "go", "/p.md")


def test_grok_adapter_enforces_denies_and_refuses_exclusive_allowlists() -> None:
    config = HarnessConfig(provider="grok")
    assert config.stdin is None
    argv = harness.render_argv(
        config,
        RunKindSettings(
            model="grok-4.7",
            permission_mode="acceptEdits",
            disallowed_tools=["Bash(git push:*)", "WebSearch"],
            max_turns=8,
        ),
        "go",
        "/runs/p.md",
        cwd="/wt/run-1",
    )
    assert "-p" not in argv
    assert argv == [
        "grok",
        "--output-format",
        "streaming-messages-json",
        "--prompt-file",
        "/runs/p.md",
        "--no-memory",
        "--cwd",
        "/wt/run-1",
        "--model",
        "grok-4.7",
        "--permission-mode",
        "acceptEdits",
        "--no-subagents",
        "--disable-web-search",
        "--disallowed-tools",
        "WebSearch",
        "--deny",
        "Bash(git push:*)",
        "--deny",
        "WebSearch",
        "--max-turns",
        "8",
    ]
    assert harness.render_stdin(config, "go", "/runs/p.md") is None
    from_form = HarnessConfig.model_validate({"provider": "grok", "command": [], "stdin": "{prompt}"})
    assert harness.render_stdin(from_form, "go", "/runs/p.md") is None

    # R3: Grok's `--allow` cannot override external settings/MCP rules, so exclusive allowed_tools fails closed.
    with pytest.raises(ValueError, match="allowed_tools"):
        harness.render_argv(config, RunKindSettings(allowed_tools=["Read", "Bash(uv run:*)"]), "go", "/runs/p.md")


def test_claude_adapter_enforces_strict_isolation_and_fails_closed_on_bypass_scoped_allows() -> None:
    config = HarnessConfig(provider="claude")
    argv = harness.render_argv(
        config,
        RunKindSettings(
            model="sonnet",
            permission_mode="acceptEdits",
            allowed_tools=["Read", "Edit", "Bash(uv run:*)", "Bash(bun test:*)"],
            disallowed_tools=["WebFetch", "WebSearch"],
        ),
        "go",
        "/p.md",
    )
    assert "--setting-sources" in argv and argv[argv.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert "--permission-prompts" in argv and argv[argv.index("--permission-prompts") + 1] == "none"
    assert argv[argv.index("--tools") + 1] == "Read,Edit,Bash"

    # Plan mode strips mutating/shell tools even if listed in allowed_tools.
    plan_argv = harness.render_argv(
        config, RunKindSettings(permission_mode="plan", allowed_tools=["Read", "Edit", "Bash"]), "go", "/p.md"
    )
    assert plan_argv[plan_argv.index("--tools") + 1] == "Read"

    # Scoped Bash allows fail closed under bypassPermissions, and non-builtin MCP tools fail under strict isolation.
    with pytest.raises(ValueError, match="bypassPermissions"):
        harness.render_argv(
            config,
            RunKindSettings(permission_mode="bypassPermissions", allowed_tools=["Read", "Bash(uv run:*)"]),
            "go",
            "/p.md",
        )
    with pytest.raises(ValueError, match="non-builtin"):
        harness.render_argv(config, RunKindSettings(allowed_tools=["mcp__custom__tool"]), "go", "/p.md")


def test_opencode_adapter_uses_isolated_agent_ordered_bash_denies_and_minimal_env() -> None:
    config = HarnessConfig(provider="opencode")
    # R1/R3: stdin delivery, explicit --dir, --pure, and dedicated primary agent defined in OPENCODE_CONFIG_CONTENT.
    edit_only = RunKinds().fork_sync
    argv = harness.render_argv(config, edit_only, "fix conflict", "/runs/p.md", cwd="/wt/run-1")
    assert argv == ["opencode", "run", "--format", "json", "--pure", "--agent", "forge-dashboard", "--dir", "/wt/run-1"]
    assert harness.render_stdin(config, "fix conflict", "/runs/p.md") == b"fix conflict"

    env = harness.render_env(
        config,
        edit_only,
        cwd="/wt/run-1",
        base_environ={
            "GH_TOKEN": "secret",
            "OPENROUTER_API_KEY": "or-key",
            "OPENCODE_CONFIG_DIR": "/tmp/oc",
            "AWS_SECRET_ACCESS_KEY": "aws",
        },
    )
    # R4: raw API keys are never forwarded into child env where shell tools could read them.
    assert "GH_TOKEN" not in env and "AWS_SECRET_ACCESS_KEY" not in env and "OPENROUTER_API_KEY" not in env
    assert env["OPENCODE_CONFIG_DIR"] == "/tmp/oc"
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1" and env["PWD"] == "/wt/run-1"
    parsed_cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    perms = parsed_cfg["permission"]
    agent_perms = parsed_cfg["agent"]["forge-dashboard"]["permission"]
    assert perms == agent_perms
    assert perms["*"] == "deny" and perms["external_directory"] == "deny"
    assert perms["bash"] == "deny" and perms["webfetch"] == "deny" and perms["websearch"] == "deny"
    assert perms["edit"] == "allow" and perms["read"] == "allow"

    # R17: explicit bash deny rules are emitted AFTER overlapping/broader allow rules (last-match-wins).
    overlapping = RunKindSettings(
        allowed_tools=["Read", "Bash(uv run pytest:*)", "Bash(uv:*)"],
        disallowed_tools=["Bash(uv run pytest:*)"],
    )
    bash_rules = json.loads(harness.render_env(config, overlapping, base_environ={})["OPENCODE_CONFIG_CONTENT"])[
        "permission"
    ]["bash"]
    keys = list(bash_rules.keys())
    assert keys.index("uv *") < keys.index("uv run pytest") < keys.index("uv run pytest *")
    assert bash_rules["uv *"] == "allow" and bash_rules["uv run pytest *"] == "deny"

    # R3: delegate project-command rules translate to granular bash allow patterns with default deny.
    delegate_env = harness.render_env(config, RunKinds().delegate, cwd="/wt/run-1", base_environ={})
    delegate_perms = json.loads(delegate_env["OPENCODE_CONFIG_CONTENT"])["permission"]
    assert delegate_perms["bash"]["*"] == "deny"
    assert delegate_perms["bash"]["uv run *"] == "allow" and delegate_perms["bash"]["bun test *"] == "allow"

    # Plan mode keeps the isolated agent and denies edit/bash even if allowed_tools requested them.
    plan_argv = harness.render_argv(
        config,
        RunKindSettings(model="opencode/beam-free", permission_mode="plan", allowed_tools=["Read", "Edit", "Bash"]),
        "go",
        "/p.md",
        cwd="/wt/p",
    )
    assert plan_argv == [
        "opencode",
        "run",
        "--format",
        "json",
        "--pure",
        "--agent",
        "forge-dashboard",
        "--dir",
        "/wt/p",
        "--model",
        "opencode/beam-free",
    ]
    plan_perms = json.loads(
        harness.render_env(
            config, RunKindSettings(permission_mode="plan", allowed_tools=["Glob", "Edit"]), base_environ={}
        )["OPENCODE_CONFIG_CONTENT"]
    )["permission"]
    assert plan_perms["glob"] == "allow"
    assert plan_perms["read"] == "deny" and plan_perms["grep"] == "deny" and plan_perms["list"] == "deny"
    assert plan_perms["edit"] == "deny" and plan_perms["bash"] == "deny" and plan_perms["webfetch"] == "deny"

    # Unrestricted plan mode allows default read-only tools while denying edits and bash.
    default_plan_perms = json.loads(
        harness.render_env(config, RunKindSettings(permission_mode="plan"), base_environ={})["OPENCODE_CONFIG_CONTENT"]
    )["permission"]
    assert default_plan_perms["read"] == "allow" and default_plan_perms["glob"] == "allow"
    assert default_plan_perms["edit"] == "deny" and default_plan_perms["bash"] == "deny"

    # R3: unknown tool rule fails closed before launch.
    with pytest.raises(ValueError, match="cannot translate"):
        harness.render_argv(config, RunKindSettings(allowed_tools=["mcp__unknown__tool"]), "go", "/p.md")
    with pytest.raises(ValueError, match="cannot translate"):
        harness.render_argv(config, RunKindSettings(disallowed_tools=["NotebookEdit"]), "go", "/p.md")
    with pytest.raises(ValueError, match="max_turns"):
        harness.render_argv(config, RunKindSettings(max_turns=3), "go", "/p.md")


def test_render_env_forwards_only_non_secret_provider_paths_and_urls() -> None:
    ambient = {
        "GH_TOKEN": "ghp_secret",
        "ANTHROPIC_API_KEY": "sk-ant-1",
        "ANTHROPIC_AUTH_TOKEN": "tok-ant-1",
        "ANTHROPIC_BASE_URL": "https://api.example.test",
        "CLAUDE_CONFIG_DIR": "/tmp/claude-cfg",
        "OPENAI_API_KEY": "sk-oai-1",
        "CODEX_HOME": "/tmp/cx",
        "XAI_API_KEY": "xai-1",
        "GROK_HOME": "/tmp/grok",
        "OPENROUTER_API_KEY": "sk-or-1",
        "OPENCODE_CONFIG_DIR": "/tmp/oc",
    }
    assert harness.render_env(HarnessConfig(provider="claude"), RunKindSettings(), base_environ=ambient) == {
        "CLAUDE_CONFIG_DIR": "/tmp/claude-cfg",
        "ANTHROPIC_BASE_URL": "https://api.example.test",
    }
    assert harness.render_env(HarnessConfig(provider="codex"), RunKindSettings(), base_environ=ambient) == {
        "CODEX_HOME": "/tmp/cx",
    }
    assert harness.render_env(HarnessConfig(provider="grok"), RunKindSettings(), base_environ=ambient) == {
        "GROK_HOME": "/tmp/grok",
    }
    assert (
        harness.render_env(
            HarnessConfig(provider="custom", command=["python"]), RunKindSettings(), base_environ=ambient
        )
        == {}
    )


def test_codex_jsonl_events_normalize_and_redact_credentials() -> None:
    started: dict[str, JsonValue] = {"type": "thread.started", "thread_id": "thr-1"}
    assert harness.normalize_record(started, "codex") == [
        {"type": "system", "subtype": "init", "provider": "codex", "session_id": "thr-1"}
    ]
    assert harness.describe_record(harness.normalize_record(started, "codex")[0]) == [
        "agent: session started (model codex)"
    ]

    msg: dict[str, JsonValue] = {"type": "item.completed", "item": {"type": "agent_message", "text": "Fixed it"}}
    assert harness.describe_record(harness.normalize_record(msg, "codex")[0]) == ["agent: Fixed it"]

    # R9: credentials in command output and MCP arguments are redacted before persistence or logging.
    bearer_val = "b" * 16
    gh_token_val = "ghp_" + ("a" * 16)
    auth_header = "Author" + "ization: Bearer " + bearer_val
    cmd_fail: dict[str, JsonValue] = {
        "type": "item.completed",
        "item": {
            "type": "command_execution",
            "command": f"curl -H '{auth_header}' https://u:p@example.com",
            "exit_code": 1,
            "aggregated_output": f"token={gh_token_val} failed",
        },
    }
    normalized_cmd = harness.normalize_record(cmd_fail, "codex")
    dumped = json.dumps(normalized_cmd)
    assert bearer_val not in dumped and gh_token_val not in dumped and "u:p@" not in dumped

    mcp_call: dict[str, JsonValue] = {
        "type": "item.completed",
        "item": {
            "type": "mcp_tool_call",
            "tool": "search",
            "arguments": {
                "pattern": "foo",
                "api_key": "sk-live-secret-99999999",
                "apiKey": "opaque-camel-key",
                "accessToken": "opaque-camel-token",
                "clientSecret": "opaque-client-secret",
                "author": "octocat",
                "inputTokens": 42,
                "nested": {"auth_token": "abc"},
            },
        },
    }
    mcp_norm = harness.normalize_record(mcp_call, "codex")
    mcp_dumped = json.dumps(mcp_norm)
    assert "sk-live-secret-99999999" not in mcp_dumped
    assert "opaque-camel-key" not in mcp_dumped and "opaque-camel-token" not in mcp_dumped
    assert "opaque-client-secret" not in mcp_dumped and "abc" not in mcp_dumped
    assert "octocat" in mcp_dumped and "42" in mcp_dumped
    assert harness.describe_record(mcp_norm[0]) == ["tool: search foo"]

    # R9: opaque runtime credential values passed via env are redacted even without known prefixes.
    secrets = harness.collect_runtime_secrets({"CUSTOM_API_TOKEN": "opaque-runtime-val-998877", "PATH": "/usr/bin"})
    assert secrets == ("opaque-runtime-val-998877",)
    assert "opaque-runtime-val-998877" not in harness.redact_text(
        "failed using opaque-runtime-val-998877", extra_secrets=secrets
    )

    file_change: dict[str, JsonValue] = {
        "type": "item.completed",
        "item": {"type": "file_change", "changes": [{"path": "src/app.py"}]},
    }
    assert harness.describe_record(harness.normalize_record(file_change, "codex")[0]) == ["tool: Edit src/app.py"]

    done = harness.normalize_record({"type": "turn.completed"}, "codex")[0]
    assert harness.result_of(done).is_error is False and harness.result_of(done).turns == 1

    failed = harness.normalize_record({"type": "turn.failed", "error": {"message": "rate limited"}}, "codex")[0]
    parsed_fail = harness.result_of(failed)
    assert parsed_fail.is_error is True and parsed_fail.result == "rate limited"


def test_opencode_normalizer_accumulates_multistep_cost_and_handles_nested_errors() -> None:
    # R15: cost across tool-calling steps and final stop step are summed into one run total.
    normalizer = TranscriptNormalizer("opencode")
    assert normalizer.feed({"type": "step_start", "sessionID": "ses_1"}) == [
        {"type": "system", "subtype": "init", "provider": "opencode", "session_id": "ses_1"}
    ]
    assert normalizer.feed({"type": "text", "part": {"text": "Checking tests"}}) == [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Checking tests"}]}}
    ]
    tool_err: dict[str, JsonValue] = {
        "type": "tool_use",
        "part": {"tool": "bash", "state": {"status": "error", "input": {"command": "uv run pytest"}, "error": "boom"}},
    }
    assert [harness.describe_record(r) for r in normalizer.feed(tool_err)] == [
        ["tool: bash uv run pytest"],
        ["tool error: boom"],
    ]
    # Structured tool errors with camelCase secret keys are redacted before stringification.
    structured_err: dict[str, JsonValue] = {
        "type": "tool_use",
        "part": {
            "tool": "mcp",
            "state": {
                "status": "error",
                "input": {"q": "x"},
                "error": {"apiKey": "opaque-structured-err-secret", "detail": "denied"},
            },
        },
    }
    structured_out = normalizer.feed(structured_err)
    assert "opaque-structured-err-secret" not in json.dumps(structured_out)
    assert "[REDACTED]" in json.dumps(structured_out)
    # Step 1 ends with tool-calls: no result yet, but its cost (0.03) is accumulated.
    assert (
        normalizer.feed({"type": "step_finish", "sessionID": "ses_1", "part": {"reason": "tool-calls", "cost": 0.03}})
        == []
    )
    # Second step_start does not emit a duplicate init record.
    assert normalizer.feed({"type": "step_start", "sessionID": "ses_1"}) == []
    # Step 2 ends with stop: emits total cost (0.03 + 0.04 = 0.07) and 2 turns.
    [finish] = normalizer.feed({"type": "step_finish", "sessionID": "ses_1", "part": {"reason": "stop", "cost": 0.04}})
    parsed = harness.result_of(finish)
    assert (parsed.is_error, parsed.session_id, parsed.cost_usd, parsed.turns) == (False, "ses_1", 0.07, 2)
    assert normalizer.finish() == []

    # OpenCode 1.19.6 nested error shape (`error.data.message`) preserves accumulated cost & turns (R20).
    err_norm = TranscriptNormalizer("opencode")
    err_norm.feed({"type": "step_start", "sessionID": "ses_err"})
    err_norm.feed({"type": "step_finish", "sessionID": "ses_err", "part": {"reason": "tool-calls", "cost": 0.03}})
    [err] = err_norm.feed({"type": "error", "error": {"name": "UnknownError", "data": {"message": "bad model"}}})
    parsed_err = harness.result_of(err)
    assert (parsed_err.is_error, parsed_err.result, parsed_err.session_id, parsed_err.turns) == (
        True,
        "bad model",
        "ses_err",
        1,
    )
    assert parsed_err.cost_usd == pytest.approx(0.03)


def test_grok_json_records_normalize_cleanly() -> None:
    # R21: Grok launches with `streaming-messages-json` and normalizes both message-shaped and native event records.
    grok_argv = harness.render_argv(HarnessConfig(provider="grok"), RunKindSettings(), "go", "/tmp/p.md", cwd="/repo")
    assert grok_argv[:3] == ["grok", "--output-format", "streaming-messages-json"]
    grok_ok: dict[str, JsonValue] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "total_cost_usd": 0.04,
    }
    assert harness.normalize_record(grok_ok, "grok") == [grok_ok]
    grok_err = harness.normalize_record({"type": "error", "message": "quota exceeded"}, "grok")[0]
    assert harness.result_of(grok_err).is_error is True and harness.result_of(grok_err).result == "quota exceeded"

    # Native `streaming-json` event records (`text`, `tool_call`, `tool_result`, `end`) also normalize into transcripts.
    text_out = harness.normalize_record({"type": "text", "content": "Working on it"}, "grok")
    assert harness.describe_record(text_out[0]) == ["agent: Working on it"]
    call_out = harness.normalize_record(
        {"type": "tool_call", "name": "Bash", "arguments": {"command": "pytest"}}, "grok"
    )
    assert harness.describe_record(call_out[0]) == ["tool: Bash pytest"]
    res_out = harness.normalize_record({"type": "tool_result", "content": "boom", "is_error": True}, "grok")
    assert harness.describe_record(res_out[0]) == ["tool error: boom"]
    end_out = harness.normalize_record(
        {"type": "end", "is_error": False, "num_turns": 3, "total_cost_usd": 0.12, "duration_ms": 950}, "grok"
    )
    parsed_end = harness.result_of(end_out[0])
    assert (parsed_end.is_error, parsed_end.turns, parsed_end.cost_usd, parsed_end.duration_ms) == (
        False,
        3,
        0.12,
        950,
    )


def test_a_trailing_grok_end_record_keeps_the_verdict_its_result_carried() -> None:
    normalizer = TranscriptNormalizer("grok")
    [verdict] = normalizer.feed({"type": "result", "subtype": "success", "is_error": False, "result": "Ship it."})
    [end] = normalizer.feed({"type": "end", "is_error": False, "num_turns": 2, "total_cost_usd": 0.05})
    parsed = harness.result_of(end)
    assert (harness.result_of(verdict).result, parsed.result, parsed.turns, parsed.cost_usd) == (
        "Ship it.",
        "Ship it.",
        2,
        0.05,
    )
    # A failed `end` reports the failure, not the earlier verdict.
    [failed] = normalizer.feed({"type": "end", "is_error": True})
    assert (harness.result_of(failed).is_error, harness.result_of(failed).result) == (True, None)
    # An error's message is never carried onto a later successful `end` as its verdict.
    retried = TranscriptNormalizer("grok")
    retried.feed({"type": "error", "message": "quota exceeded"})
    [recovered] = retried.feed({"type": "end", "is_error": False})
    assert harness.result_of(recovered).result is None


def test_opencode_turns_without_a_stop_step_get_one_result_when_the_stream_ends() -> None:
    assert TranscriptNormalizer("opencode").finish() == []
    normalizer = TranscriptNormalizer("opencode")
    normalizer.feed({"type": "step_start", "sessionID": "ses_cut"})
    normalizer.feed({"type": "step_finish", "sessionID": "ses_cut", "part": {"reason": "tool-calls", "cost": 0.02}})
    normalizer.feed({"type": "step_finish", "sessionID": "ses_cut", "part": {"reason": "length", "cost": 0.01}})
    [result] = normalizer.finish()
    parsed = harness.result_of(result)
    assert (parsed.is_error, parsed.session_id, parsed.turns) == (False, "ses_cut", 2)
    assert parsed.cost_usd == pytest.approx(0.03)
    assert normalizer.finish() == []


def test_opencode_exact_bash_rule_does_not_widen_to_prefix_wildcard() -> None:
    # R22: `Bash(git status)` stays exact (`git status` only); `Bash(uv run:*)` expands to prefix + wildcard.
    settings = RunKindSettings(
        permission_mode="acceptEdits",
        allowed_tools=["Read", "Bash(git status)", "Bash(uv run:*)"],
        disallowed_tools=["Bash(uv run deploy)"],
    )
    env = harness.render_env(HarnessConfig(provider="opencode"), settings, base_environ={})
    perms = json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]
    bash = perms["bash"]
    assert bash["*"] == "deny"
    assert bash["git status"] == "allow"
    assert "git status *" not in bash
    assert bash["uv run"] == "allow" and bash["uv run *"] == "allow"
    assert bash["uv run deploy"] == "deny" and "uv run deploy *" not in bash


def test_render_env_rejects_credential_bearing_provider_base_urls() -> None:
    # R23: forwarded endpoint URLs must never carry embedded userinfo/passwords into child environments.
    for provider, var in (
        ("claude", "ANTHROPIC_BASE_URL"),
        ("codex", "OPENAI_BASE_URL"),
        ("grok", "XAI_BASE_URL"),
    ):
        with pytest.raises(ValueError, match="embedded credentials"):
            harness.render_env(
                HarnessConfig(provider=provider),
                RunKindSettings(),
                base_environ={var: "https://user:secret-pass@proxy.example.test/v1"},
            )
    clean_env = harness.render_env(
        HarnessConfig(provider="claude"),
        RunKindSettings(),
        base_environ={"ANTHROPIC_BASE_URL": "https://proxy.example.test/v1"},
    )
    assert clean_env["ANTHROPIC_BASE_URL"] == "https://proxy.example.test/v1"


@pytest.mark.parametrize(
    "line",
    [
        'AWS_SECRET_ACCESS_KEY="{v}"',
        "export GITHUB_TOKEN={v}",
        "db_passphrase: {v}",
        "--signing-key {v}",
        '{{"sessionCookie": "{v}"}}',
    ],
)
def test_redact_text_uses_the_same_secret_names_as_structured_records(line: str) -> None:
    secret = "wJalrXUtnFEMI-K7MDENG-EXAMPLEKEY"
    redacted = harness.redact_text(line.format(v=secret))
    assert secret not in redacted and "[REDACTED]" in redacted


def test_redact_text_replaces_the_longest_runtime_secret_first() -> None:
    short, long = "abcdefgh-short", "abcdefgh-short-and-longer"
    assert harness.redact_text(f"saw {long}", extra_secrets=[short, long]) == "saw [REDACTED]"


def test_redact_text_strips_cli_flag_and_prefixed_camel_credentials() -> None:
    # R26: cover `--api-key VALUE`, `clientToken=VALUE`, etc. without corrupting benign metrics.
    v1, v2, v3, v4 = "f" * 12, "q" * 12, "c" * 12, "k" * 12
    sample = f"cmd --api-key {v1} --client-secret '{v2}' clientToken={v3} xApiKey: {v4} input_tokens=120 author=alice"
    redacted = harness.redact_text(sample)
    for leaked in (v1, v2, v3, v4):
        assert leaked not in redacted
    assert "input_tokens=120" in redacted and "author=alice" in redacted


@pytest.mark.parametrize(
    "body",
    [
        "conftest.py sets password=hunter2-fixture",
        'the fixture passes "token": "hunter2-fixture" to the client',
        "logs password: 'hunter2-fixture' on start",
        'logs password: "hunter2-fixture" on start',
    ],
)
def test_redaction_keeps_an_agent_issue_report_parseable(body: str) -> None:
    report = json.dumps({"title": "Fixture leaks a credential", "body": body})
    text = f"Done.\n```forge-issue\n{report}\n```"
    [normalized] = TranscriptNormalizer("claude").feed({"type": "result", "is_error": False, "result": text})
    redacted = harness.result_of(normalized).result
    parsed = AgentIssueReport.from_result(redacted)
    assert redacted is not None and "hunter2-fixture" not in redacted
    assert parsed is not None and "[REDACTED]" in parsed.body


def test_custom_transcripts_read_as_redacted_stream_json() -> None:
    records: list[dict[str, JsonValue]] = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "token ghp_A1b2C3d4E5f6G7h8I9j0"}]}},
        {"type": "result", "is_error": False, "result": "Done", "total_cost_usd": 0.5},
    ]
    custom, claude = TranscriptNormalizer("custom"), TranscriptNormalizer("claude")
    normalized = [line for record in records for line in custom.feed(record)] + custom.finish()
    assert normalized == [line for record in records for line in claude.feed(record)] + claude.finish()
    assert "ghp_" not in json.dumps(normalized)
    result = harness.result_of(normalized[-1])
    assert result.result == "Done" and not result.is_error


def test_claude_branch_review_disables_tools_and_session_persistence() -> None:
    argv, stdin = harness.subscription_command("claude", "claude", RunKinds().review, "diff", "/p", review=True)
    assert argv[argv.index("--tools") + 1] == ""
    assert "--safe-mode" in argv and "--no-session-persistence" in argv and "--strict-mcp-config" in argv
    assert stdin == b"diff"


def _flag_counts(argv: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for token in argv:
        if token.startswith("-"):
            counts[token] = counts.get(token, 0) + 1
    return counts


def test_claude_subscription_command_agrees_with_claude_adapter_on_shared_flags() -> None:
    populated = RunKindSettings(
        model="sonnet",
        permission_mode="acceptEdits",
        allowed_tools=["Read", "Edit", "Bash(uv run:*)"],
        disallowed_tools=["WebSearch", "Agent"],
        max_turns=7,
    )
    # review=True agrees with the Claude adapter on base stream-json, model, permission-mode, and max-turns,
    # while dropping configured allowed/disallowed tools and locking tools to "".
    review_settings = RunKindSettings(model=populated.model, permission_mode="plan", max_turns=populated.max_turns)
    adapter_review = harness.render_argv(HarnessConfig(provider="claude"), review_settings, "diff", "/p")
    sub_review, review_stdin = harness.subscription_command("claude", "claude", populated, "diff", "/p", review=True)

    assert review_stdin == b"diff"
    assert sub_review[: len(LEGACY_CLAUDE_COMMAND)] == adapter_review[: len(LEGACY_CLAUDE_COMMAND)]
    for flag in ("--model", "--permission-mode", "--max-turns"):
        assert sub_review[sub_review.index(flag) + 1] == adapter_review[adapter_review.index(flag) + 1]
    assert sub_review[sub_review.index("--setting-sources") + 1] == ""
    assert sub_review[sub_review.index("--permission-prompts") + 1] == "none"
    assert sub_review[sub_review.index("--tools") + 1] == ""
    assert sub_review[sub_review.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert {"--strict-mcp-config", "--safe-mode", "--no-session-persistence"} <= set(sub_review)
    assert "--allowedTools" not in sub_review and "--disallowedTools" not in sub_review
    assert all(count == 1 for count in _flag_counts(sub_review).values())

    # review=False agrees with the Claude adapter on shared flags and tool isolation, uses user settings,
    # and deduplicates Agent/Task in --disallowedTools without duplicating isolation flags.
    expected_sub_settings = populated.model_copy(update={"disallowed_tools": ["WebSearch", "Agent", "Task"]})
    adapter_sub = harness.render_argv(HarnessConfig(provider="claude"), expected_sub_settings, "go", "/p")
    sub_run, run_stdin = harness.subscription_command("claude", "/opt/claude", populated, "go", "/p", review=False)

    assert run_stdin == b"go" and sub_run[0] == "/opt/claude"
    assert sub_run[1 : len(LEGACY_CLAUDE_COMMAND)] == adapter_sub[1 : len(LEGACY_CLAUDE_COMMAND)]
    for flag in (
        "--model",
        "--permission-mode",
        "--permission-prompts",
        "--tools",
        "--allowedTools",
        "--disallowedTools",
        "--max-turns",
    ):
        assert sub_run[sub_run.index(flag) + 1] == adapter_sub[adapter_sub.index(flag) + 1]
    assert sub_run[sub_run.index("--setting-sources") + 1] == "user"
    assert sub_run[sub_run.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert "--strict-mcp-config" in sub_run
    assert all(count == 1 for count in _flag_counts(sub_run).values())

    # Default RunKindSettings with review=False omits --tools while still isolating and disallowing Agent,Task.
    default_sub, _ = harness.subscription_command("claude", "claude", RunKindSettings(), "go", "/p", review=False)
    assert "--tools" not in default_sub and "--allowedTools" not in default_sub
    assert default_sub[default_sub.index("--setting-sources") + 1] == "user"
    assert default_sub[default_sub.index("--disallowedTools") + 1] == "Agent,Task"
    assert all(count == 1 for count in _flag_counts(default_sub).values())

    # Scoped allowed_tools under bypassPermissions fails closed on subscription runs just like the adapter.
    with pytest.raises(ValueError, match="bypassPermissions"):
        harness.subscription_command(
            "claude",
            "claude",
            RunKindSettings(permission_mode="bypassPermissions", allowed_tools=["Read", "Bash(uv run:*)"]),
            "go",
            "/p",
            review=False,
        )


def test_typed_provider_vocabulary_derives_every_set_and_emits_flat_enums() -> None:
    routes = get_args(ProviderRoute)
    builtins = get_args(BuiltinProvider)
    harnesses = get_args(HarnessProvider)
    sessions = get_args(SessionProvider)

    assert routes == PROVIDER_ROUTES == ("claude", "codex", "grok")
    assert builtins == ("claude", "codex", "grok", "opencode")
    assert harnesses == ("claude", "codex", "grok", "opencode", "custom")
    assert sessions == ("claude", "codex", "grok", "opencode", "t3")
    assert set(routes) < set(builtins) < set(harnesses)
    assert set(builtins) < set(sessions)
    assert all(is_provider_route(r) for r in routes)
    assert not is_provider_route("opencode") and not is_provider_route("custom") and not is_provider_route("t3")

    assert HarnessConfig.model_json_schema()["properties"]["provider"]["enum"] == list(harnesses)
    assert AgentRunRecord.model_json_schema()["properties"]["provider"]["enum"] == list(harnesses)
    assert AgentSession.model_json_schema()["properties"]["provider"]["enum"] == list(sessions)
    assert AgentProcess.model_json_schema()["properties"]["provider"]["enum"] == list(sessions)
    route_variants = AgentsConfig.model_json_schema()["properties"]["harness_route"]["anyOf"]
    assert {"enum": list(routes), "type": "string"} in route_variants


def test_grok_branch_review_disables_builtin_and_mcp_tools() -> None:
    argv, stdin = harness.subscription_command("grok", "grok", RunKinds().review, "diff", "/p", review=True)
    assert argv[argv.index("--tools") + 1] == "todo_write"
    assert argv[argv.index("--disallowed-tools") + 1].split(",") == ["todo_write", "search_tool", "use_tool"]
    assert {"MCPTool", "strict", "streaming-messages-json", "--no-memory", "--no-subagents"} <= set(argv)
    assert argv[argv.index("--prompt-file") + 1] == "/p" and stdin is None


def test_codex_normalizer_reports_the_last_agent_message_as_the_result() -> None:
    normalizer = TranscriptNormalizer("codex")
    normalizer.feed({"type": "item.completed", "item": {"type": "agent_message", "text": "Draft"}})
    normalizer.feed({"type": "item.completed", "item": {"type": "agent_message", "text": "Final verdict"}})
    [done] = normalizer.feed({"type": "turn.completed"})
    assert harness.result_of(done).result == "Final verdict"
    [failed] = normalizer.feed({"type": "turn.failed", "error": {"message": "rate limited"}})
    assert harness.result_of(failed).result == "rate limited"
    [silent] = TranscriptNormalizer("codex").feed({"type": "turn.completed"})
    assert "result" not in silent


def test_redact_text_finds_credentials_nested_in_other_values() -> None:
    secret = "hunter2-nested-fixture"
    for line in (f'{{"input": "password={secret}"}}', f"note: password={secret}", f"--message 'token: {secret}'"):
        redacted = harness.redact_text(line)
        assert secret not in redacted and "[REDACTED]" in redacted, redacted
    assert (
        harness.redact_text("input_tokens=120 token_count: 4 author=alice")
        == "input_tokens=120 token_count: 4 author=alice"
    )


@pytest.mark.parametrize("run", ["AbCdEf0123456789_-", "a-", "x_"])
def test_redaction_stays_linear_on_long_identifier_like_runs(run: str) -> None:
    text = run * (64 * 1024 // len(run))
    started = time.perf_counter()
    assert harness.redact_text(text) == text
    assert time.perf_counter() - started < 2.0


def test_redaction_handles_long_delimited_tokens_without_recursion_or_slowdown() -> None:
    hex_dump = "aa:" * 2000 + "bb"
    started = time.perf_counter()
    assert harness.redact_text(hex_dump) == hex_dump
    assert time.perf_counter() - started < 1.0

    tail_secret = "p" * 16
    query = "&".join(f"k{i}=v{i}" for i in range(1500)) + f"&password={tail_secret}"
    started = time.perf_counter()
    redacted = harness.redact_text(query)
    assert time.perf_counter() - started < 1.0
    assert tail_secret not in redacted and redacted.endswith("&password=[REDACTED]")
    assert harness.redact_text("password=   ") == "password=   "


def test_redact_text_masks_prefixed_provider_tokens_in_free_text() -> None:
    tokens = [
        "ghp_" + "a" * 16,
        "github_pat_" + "b" * 16,
        "sk-" + "c" * 20,
        "xai-" + "d" * 20,
        "AKIA" + "E" * 16,
    ]
    sample = "using " + " and ".join(tokens)
    redacted = harness.redact_text(sample)
    for token in tokens:
        assert token not in redacted
    assert redacted.count("[REDACTED]") == len(tokens)


def test_tool_rule_normalization_and_enforcement_edge_cases() -> None:
    # Whitespace-padded tool rules are trimmed before adapter translation.
    codex_argv = harness.render_argv(
        HarnessConfig(provider="codex"),
        RunKindSettings(permission_mode="bypassPermissions", disallowed_tools=[" WebSearch "]),
        "go",
        "/p.md",
    )
    assert 'web_search="disabled"' in codex_argv

    oc_env = harness.render_env(
        HarnessConfig(provider="opencode"),
        RunKindSettings(allowed_tools=[" Read "], disallowed_tools=[" Bash "]),
    )
    assert json.loads(oc_env["OPENCODE_CONFIG_CONTENT"])["permission"]["read"] == "allow"

    # A tool listed in both allowed_tools and whole disallowed_tools is omitted from Claude's --tools.
    claude_argv = harness.render_argv(
        HarnessConfig(provider="claude"),
        RunKindSettings(allowed_tools=["Read", "Bash"], disallowed_tools=["Bash"]),
        "go",
        "/p.md",
    )
    assert claude_argv[claude_argv.index("--tools") + 1] == "Read"


def test_codex_normalizer_tracks_turns_session_id_errors_and_multi_file_changes() -> None:
    normalizer = TranscriptNormalizer("codex")
    normalizer.feed({"type": "thread.started", "thread_id": "thr_codex_1"})
    # Boolean exit_code=True is not a non-zero command failure; integer exit_code=2 emits a tool_result error.
    bool_recs = normalizer.feed(
        {"type": "item.completed", "item": {"type": "command_execution", "command": "echo ok", "exit_code": True}}
    )
    assert len(bool_recs) == 1
    fail_recs = normalizer.feed(
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "pytest",
                "exit_code": 2,
                "aggregated_output": "1 failed",
            },
        }
    )
    assert len(fail_recs) == 2 and any("tool error: 1 failed" in line for line in harness.describe_record(fail_recs[1]))

    # Multi-file change emits an Edit tool_use for every changed path.
    edit_recs = normalizer.feed(
        {
            "type": "item.completed",
            "item": {"type": "file_change", "changes": [{"path": "src/a.py"}, {"path": "src/b.py"}]},
        }
    )
    described = harness.describe_record(edit_recs[0])
    assert any("src/a.py" in line for line in described) and any("src/b.py" in line for line in described)

    # Multi-turn counts accumulate and attach thread_id as session_id.
    [turn1] = normalizer.feed({"type": "turn.completed"})
    [turn2] = normalizer.feed({"type": "turn.completed"})
    assert (harness.result_of(turn1).turns, harness.result_of(turn2).turns) == (1, 2)
    assert harness.result_of(turn2).session_id == "thr_codex_1"

    # Plain-string error payloads are preserved rather than replaced with a generic message.
    [err] = harness.normalize_record({"type": "error", "error": "rate limit exceeded"}, "codex")
    assert harness.result_of(err).result == "rate limit exceeded"


def test_grok_and_opencode_normalizers_carry_streamed_text_and_late_steps() -> None:
    # Grok streaming-json text chunks become the closing `end` result, reset across tool calls.
    grok = TranscriptNormalizer("grok")
    grok.feed({"type": "text", "content": "Before tool"})
    grok.feed({"type": "tool_call", "name": "Read", "arguments": {}})
    grok.feed({"type": "text", "content": "No regressions "})
    grok.feed({"type": "text", "content": "found."})
    [grok_end] = grok.feed({"type": "end", "usage": {"total_cost_usd": 0.01}, "turns": 1})
    assert harness.result_of(grok_end).result == "No regressions found."

    # OpenCode captures assistant text after the last tool call, defaults empty tool names,
    # and reports extra steps arriving after an earlier stop on finish().
    oc = TranscriptNormalizer("opencode")
    [empty_tool] = oc.feed({"type": "tool_use", "part": {"tool": "", "state": {"input": {}}}})
    assert harness.describe_record(empty_tool) == ["tool: tool"]
    oc.feed({"type": "text", "part": {"text": "Completed cleanly."}})
    [stopped] = oc.feed({"type": "step_finish", "sessionID": "ses_oc", "part": {"reason": "stop", "cost": 0.02}})
    assert harness.result_of(stopped).result == "Completed cleanly."
    oc.feed({"type": "step_finish", "sessionID": "ses_oc", "part": {"reason": "tool-calls", "cost": 0.03}})
    [tail] = oc.finish(ok=False)
    parsed = harness.result_of(tail)
    assert parsed.is_error is True and parsed.turns == 2 and parsed.cost_usd == pytest.approx(0.05)
