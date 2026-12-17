"""Agent harness provider adapters, argv/env rendering, redaction, and normalized transcripts.

Supports built-in execution adapters (`claude`, `codex`, `grok`, `opencode`)
plus a `custom` static-executable argv template delivering prompts via stdin or
`{prompt_path}`. Every built-in adapter maps `RunKindSettings` onto its own CLI
flags and environment (or fails closed before launch when a requested tool
restriction cannot be enforced), translates native JSONL output into canonical
stream-json records (`system`, `assistant`, `user`, `result`), and redacts
credential-bearing fields before persistence, logging, or event publication.
"""

from __future__ import annotations

import functools
import json
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from forge_dashboard.core.ui import ui
from forge_dashboard.domain.providers import HarnessProvider as HarnessProvider
from forge_dashboard.domain.providers import ProviderRoute as ProviderRoute

PermissionMode = Literal["default", "acceptEdits", "bypassPermissions", "plan"]

LEGACY_CLAUDE_COMMAND: tuple[str, ...] = ("claude", "-p", "--output-format", "stream-json", "--verbose")
DEFAULT_MODEL_ARGS: tuple[str, ...] = ("--model", "{model}")
DEFAULT_PERMISSION_ARGS: tuple[str, ...] = ("--permission-mode", "{permission_mode}")
DEFAULT_ALLOWED_TOOLS_ARGS: tuple[str, ...] = ("--allowedTools", "{tools}")
DEFAULT_DISALLOWED_TOOLS_ARGS: tuple[str, ...] = ("--disallowedTools", "{tools}")
DEFAULT_MAX_TURNS_ARGS: tuple[str, ...] = ("--max-turns", "{max_turns}")

PROVIDER_EXECUTABLES: dict[HarnessProvider, str] = {
    "claude": "claude",
    "codex": "codex",
    "grok": "grok",
    "opencode": "opencode",
    "custom": "",
}
_FILE_PROMPT_PROVIDERS = frozenset({"grok"})
_CODEX_SANDBOX_BY_PERMISSION: dict[PermissionMode, str] = {
    "plan": "read-only",
    "default": "workspace-write",
    "acceptEdits": "workspace-write",
    "bypassPermissions": "danger-full-access",
}
_WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
# Only non-secret config paths and base URLs are forwarded into provider subprocesses.
# Raw API keys stay out of child environments so project shell commands cannot read them;
# built-in CLIs authenticate through their own credential stores under HOME / XDG_DATA_HOME.
_PROVIDER_ENV_ALLOWLIST: dict[HarnessProvider, tuple[str, ...]] = {
    "claude": ("CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL"),
    "codex": ("CODEX_HOME", "OPENAI_BASE_URL"),
    "grok": ("GROK_HOME", "XAI_BASE_URL"),
    "opencode": ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"),
    "custom": (),
}
_PROVIDER_URL_ENV_KEYS = frozenset({"ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "XAI_BASE_URL"})
_CLAUDE_BUILTIN_TOOLS = frozenset(
    {
        "Read",
        "Edit",
        "Write",
        "MultiEdit",
        "Glob",
        "Grep",
        "Bash",
        "NotebookEdit",
        "WebFetch",
        "WebSearch",
        "TodoWrite",
        "Agent",
        "Task",
        "Skill",
        "LS",
    }
)
_CLAUDE_PLAN_DISALLOWED = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"})
_OPENCODE_AGENT_NAME = "forge-dashboard"

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_BASH_PATTERN_RE = re.compile(r"^Bash\((.+)\)$")
_OPENCODE_TOOL_MAP: dict[str, str] = {
    "Read": "read",
    "Edit": "edit",
    "Write": "edit",
    "MultiEdit": "edit",
    "Glob": "glob",
    "Grep": "grep",
    "WebFetch": "webfetch",
    "WebSearch": "websearch",
    "Bash": "bash",
}

_KEY_WORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[0-9]+")
_SECRET_SINGLE_WORDS = frozenset(
    {
        "apikey",
        "secret",
        "secrets",
        "password",
        "passwd",
        "passphrase",
        "authorization",
        "auth",
        "oauth",
        "credential",
        "credentials",
        "cookie",
        "cookies",
    }
)
_SECRET_WORD_PAIRS = frozenset(
    {
        ("api", "key"),
        ("access", "key"),
        ("private", "key"),
        ("session", "key"),
        ("signing", "key"),
        ("secret", "key"),
        ("client", "key"),
        ("ssh", "key"),
        ("encryption", "key"),
    }
)
_TOKEN_METRIC_WORDS = frozenset({"count", "counts", "limit", "limits", "usage", "budget", "window"})
_MIN_RUNTIME_SECRET_LEN = 8
# Any name; `_redact_named_values` redacts the value only when `_is_secret_key` says the name holds a credential.
_SECRET_NAME = r"(?P<key>[A-Za-z0-9_-]+)"
# A secret's value is quoted (plainly, or with the escaped quotes of text nested in a JSON string) or bare. A bare
# value stops at quotes and backslashes, so redacting text that holds JSON, such as an agent's issue report, keeps
# that JSON valid.
_SECRET_VALUE_RE = re.compile(r"""\\"(?:(?!\\").)+\\"|"(?:[^"\\]|\\.)+"|'(?:[^'\\]|\\.)+'|[^\s,;}\]"'\\]+""")

_SECRET_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})\b"), "[REDACTED]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|xai-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})\b"), "[REDACTED]"),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._+/=-]{8,}\b", re.IGNORECASE), r"\1 [REDACTED]"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
)

# Name prefixes matched before `_SECRET_VALUE_RE` so non-secret keys never scan or recurse over their values.
# A name starts only where a run of name characters starts; matching from inside a long run (base64,
# UUIDs, dashed separators) would rescan the run from every boundary in it, quadratic in its length.
_NAMED_SECRET_PREFIXES: tuple[re.Pattern[str], ...] = (
    re.compile(rf"""(?P<name>(?:\\?['"])?(?<![A-Za-z0-9_-]){_SECRET_NAME}(?:\\?['"])?\s*[:=]\s*)"""),
    re.compile(rf"(?P<name>(?<![A-Za-z0-9_-])--?{_SECRET_NAME}\s+)"),
)


def _redact_named_values(pattern: re.Pattern[str], text: str) -> str:
    """Redact values whose preceding name is a secret key, advancing past non-secret names in O(n) without recursion."""
    parts: list[str] = []
    out_pos = 0
    scan_pos = 0
    while (key_match := pattern.search(text, scan_pos)) is not None:
        if not _is_secret_key(key_match["key"]):
            scan_pos = key_match.end()
            continue
        value_match = _SECRET_VALUE_RE.match(text, key_match.end())
        if value_match is None:
            scan_pos = key_match.end()
            continue
        value = value_match.group(0)
        quote = '\\"' if value.startswith('\\"') else value[0] if value[0] in "\"'" else ""
        parts.append(text[out_pos : key_match.start()])
        parts.append(f"{key_match['name']}{quote}[REDACTED]{quote}")
        out_pos = scan_pos = value_match.end()
    if not parts:
        return text
    parts.append(text[out_pos:])
    return "".join(parts)


# Bounded: transcripts repeat a few names many times, but a long-running dashboard sees an open-ended set.
@functools.lru_cache(maxsize=4096)
def _is_secret_key(key: str) -> bool:
    """Whether a structured JSON key or environment variable name carries credentials (snake, kebab, or camelCase)."""
    words = [part.lower() for part in _KEY_WORD_RE.findall(key)]
    if not words:
        return False
    word_set = set(words)
    if word_set & _SECRET_SINGLE_WORDS:
        return True
    if "token" in word_set and not (word_set & _TOKEN_METRIC_WORDS):
        return True
    return any((words[i], words[i + 1]) in _SECRET_WORD_PAIRS for i in range(len(words) - 1))


class HarnessConfig(BaseModel):
    """How to invoke the agent CLI, via a built-in provider adapter or a custom argv template."""

    provider: HarnessProvider = Field(
        "claude",
        json_schema_extra=ui(
            widget="select",
            enum_labels={
                "claude": "Claude Code",
                "codex": "Codex",
                "grok": "Grok",
                "opencode": "OpenCode",
                "custom": "Custom command",
            },
            help="Built-in provider adapter, or Custom command to supply an explicit static-executable argv template.",
        ),
    )
    command: list[str] = Field(
        default_factory=list,
        json_schema_extra=ui(
            widget="tags",
            advanced=True,
            help=(
                "Optional custom argv template (static executable; use stdin or {prompt_path}, never {prompt} in argv)."
            ),
        ),
    )
    stdin: str | None = Field(
        "{prompt}",
        json_schema_extra=ui(
            advanced=True,
            help="Template written to stdin for stdin-based providers or custom commands; empty sends nothing.",
        ),
    )
    model_args: list[str] = Field(
        default_factory=lambda: list(DEFAULT_MODEL_ARGS), json_schema_extra=ui(widget="tags", advanced=True)
    )
    permission_args: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PERMISSION_ARGS),
        json_schema_extra=ui(widget="tags", advanced=True),
    )
    allowed_tools_args: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS_ARGS), json_schema_extra=ui(widget="tags", advanced=True)
    )
    disallowed_tools_args: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DISALLOWED_TOOLS_ARGS), json_schema_extra=ui(widget="tags", advanced=True)
    )
    max_turns_args: list[str] = Field(
        default_factory=lambda: list(DEFAULT_MAX_TURNS_ARGS), json_schema_extra=ui(widget="tags", advanced=True)
    )

    @model_validator(mode="after")
    def _validate_and_migrate(self) -> Self:
        # Migrate saved configs that still carry the pre-adapter default Claude argv so changing `provider`
        # switches both the launched executable and the transcript parser together.
        if self.provider != "custom" and tuple(self.command) == LEGACY_CLAUDE_COMMAND:
            self.command = []

        if self.command:
            if self.provider not in ("claude", "custom"):
                raise ValueError("clear `command` to use a built-in provider adapter, or set `provider='custom'`")
            if not self.command[0].strip():
                raise ValueError("custom harness command needs an executable as command[0]")
            if _PLACEHOLDER.search(self.command[0]) is not None:
                raise ValueError("custom harness executable (command[0]) must be static without placeholders")

        for field_name in (
            "command",
            "model_args",
            "permission_args",
            "allowed_tools_args",
            "disallowed_tools_args",
            "max_turns_args",
        ):
            for part in getattr(self, field_name):
                if "{prompt}" in part:
                    raise ValueError(
                        f"{field_name} must not interpolate {{prompt}} into argv; "
                        "deliver prompts via stdin or {prompt_path}"
                    )

        if "stdin" not in self.model_fields_set and not self.command and self.provider in _FILE_PROMPT_PROVIDERS:
            self.stdin = None
        return self


class RunKindSettings(BaseModel):
    """Options for one kind of agent run."""

    model: str | None = Field(None, json_schema_extra=ui(widget="model-picker", help="Empty uses the CLI default."))
    permission_mode: PermissionMode = Field("acceptEdits", json_schema_extra=ui(widget="select"))
    allowed_tools: list[str] = Field(default_factory=list, json_schema_extra=ui(widget="tags"))
    disallowed_tools: list[str] = Field(default_factory=list, json_schema_extra=ui(widget="tags"))
    max_turns: int | None = Field(None, ge=1, le=500)
    timeout_s: int = Field(1800, ge=60, le=24 * 3600, json_schema_extra=ui(widget="duration"))

    @field_validator("allowed_tools", "disallowed_tools")
    @classmethod
    def _strip_tool_rules(cls, rules: list[str]) -> list[str]:
        """Every adapter matches rules by name, so `" Read "` means `Read`; a blank rule stays and fails closed."""
        return [rule.strip() for rule in rules]


EDIT_ONLY_TOOLS = ["Read", "Edit", "Write", "MultiEdit", "Glob", "Grep"]


def _edit_only() -> RunKindSettings:
    """The agent edits files; the dashboard runs every git command itself."""
    return RunKindSettings(allowed_tools=list(EDIT_ONLY_TOOLS), disallowed_tools=["Bash", "WebFetch", "WebSearch"])


# The commands implementation work needs: tests, linters, type checks, and dependency tools. Delegated
# issues carry text anyone can write, so a run may not reach for arbitrary commands, the network, or git.
PROJECT_COMMANDS = [
    "Bash(uv run:*)",
    "Bash(uv sync:*)",
    "Bash(uv lock:*)",
    "Bash(uv add:*)",
    "Bash(uv remove:*)",
    "Bash(bun test:*)",
    "Bash(bun run:*)",
    "Bash(bun install:*)",
    "Bash(bun add:*)",
    "Bash(bun remove:*)",
    "Bash(cargo test:*)",
    "Bash(cargo build:*)",
    "Bash(cargo check:*)",
    "Bash(cargo clippy:*)",
    "Bash(cargo fmt:*)",
    "Bash(cargo update:*)",
]


def _with_project_commands() -> RunKindSettings:
    """The agent edits files and runs the project's own tools; git stays with the dashboard."""
    return RunKindSettings(
        allowed_tools=[*EDIT_ONLY_TOOLS, *PROJECT_COMMANDS], disallowed_tools=["WebFetch", "WebSearch"]
    )


class RunKinds(BaseModel):
    """Per-kind options. Conflict resolution is edit-only; implementation work may run the project's own tools."""

    fork_sync: RunKindSettings = Field(default_factory=_edit_only, json_schema_extra=ui(group="Fork sync"))
    standards: RunKindSettings = Field(default_factory=_edit_only, json_schema_extra=ui(group="Bring up to standards"))
    adopt: RunKindSettings = Field(default_factory=_edit_only, json_schema_extra=ui(group="Adopt"))
    delegate: RunKindSettings = Field(
        default_factory=_with_project_commands, json_schema_extra=ui(group="Delegate issue")
    )
    update_deps: RunKindSettings = Field(
        default_factory=_with_project_commands, json_schema_extra=ui(group="Update dependencies")
    )
    review: RunKindSettings = Field(
        default_factory=lambda: RunKindSettings(permission_mode="plan"), json_schema_extra=ui(group="Branch review")
    )


RunKind = Literal["fork_sync", "standards", "adopt", "delegate", "update_deps", "review"]


def effective_provider(harness: HarnessConfig) -> HarnessProvider:
    """The resolved adapter governing executable, environment, and transcript normalization."""
    if harness.command:
        return "custom"
    return harness.provider


def executable_of(harness: HarnessConfig) -> str:
    """The executable name that will be spawned for `harness`."""
    if harness.command:
        return harness.command[0]
    return PROVIDER_EXECUTABLES[harness.provider]


def _has_custom_arg_templates(harness: HarnessConfig) -> bool:
    return (
        tuple(harness.model_args) != DEFAULT_MODEL_ARGS
        or tuple(harness.permission_args) != DEFAULT_PERMISSION_ARGS
        or tuple(harness.allowed_tools_args) != DEFAULT_ALLOWED_TOOLS_ARGS
        or tuple(harness.disallowed_tools_args) != DEFAULT_DISALLOWED_TOOLS_ARGS
        or tuple(harness.max_turns_args) != DEFAULT_MAX_TURNS_ARGS
    )


def _render_custom_argv(
    base_command: Iterable[str], harness: HarnessConfig, settings: RunKindSettings, values: Mapping[str, str]
) -> list[str]:
    command_list = list(base_command)
    if not command_list:
        raise ValueError("custom harness requires a non-empty `command`")

    def substitute(parts: Iterable[str], extra: Mapping[str, str]) -> list[str]:
        merged = {**values, **extra}
        return [_fill(part, merged) for part in parts]

    argv = [command_list[0], *substitute(command_list[1:], {})]
    if settings.model:
        argv += substitute(harness.model_args, {"model": settings.model})
    argv += substitute(harness.permission_args, {"permission_mode": settings.permission_mode})
    if settings.allowed_tools:
        argv += substitute(harness.allowed_tools_args, {"tools": ",".join(settings.allowed_tools)})
    if settings.disallowed_tools:
        argv += substitute(harness.disallowed_tools_args, {"tools": ",".join(settings.disallowed_tools)})
    if settings.max_turns is not None:
        argv += substitute(harness.max_turns_args, {"max_turns": str(settings.max_turns)})
    return argv


def _claude_tool_base(rule: str) -> str:
    return rule.split("(", 1)[0].strip()


def _claude_isolation_args(
    settings: RunKindSettings,
    *,
    setting_sources: str = "",
    disable_tools: bool = False,
) -> list[str]:
    """Flags that confine a restricted Claude run to its listed tools; empty for an unrestricted run."""
    if not disable_tools and not (settings.allowed_tools or settings.disallowed_tools):
        return []
    # Isolate restricted runs from user/project settings and MCP servers so unlisted tools cannot slip through.
    argv = ["--setting-sources", setting_sources, "--strict-mcp-config", "--permission-prompts", "none"]
    if disable_tools:
        return [*argv, "--tools", ""]
    if settings.allowed_tools:
        whole_denies = {rule.strip() for rule in settings.disallowed_tools if "(" not in rule}
        enabled_tools: list[str] = []
        for rule in settings.allowed_tools:
            base = _claude_tool_base(rule)
            if base not in _CLAUDE_BUILTIN_TOOLS:
                raise ValueError(
                    f"claude adapter cannot enforce non-builtin allowed_tools rule {rule!r} under strict isolation"
                )
            if "(" in rule and settings.permission_mode == "bypassPermissions":
                raise ValueError("claude adapter cannot enforce scoped allowed_tools rules under bypassPermissions")
            if base in whole_denies:
                continue
            if settings.permission_mode == "plan" and base in _CLAUDE_PLAN_DISALLOWED:
                continue
            if base not in enabled_tools:
                enabled_tools.append(base)
        argv += ["--tools", ",".join(enabled_tools)]
    return argv


def _render_claude_argv(
    settings: RunKindSettings,
    *,
    executable: str = LEGACY_CLAUDE_COMMAND[0],
    setting_sources: str = "",
    disable_tools: bool = False,
    extra_args: Iterable[str] = (),
) -> list[str]:
    argv = [executable, *LEGACY_CLAUDE_COMMAND[1:]]
    if settings.model:
        argv += ["--model", settings.model]
    argv += ["--permission-mode", settings.permission_mode]
    argv += _claude_isolation_args(settings, setting_sources=setting_sources, disable_tools=disable_tools)
    argv.extend(extra_args)
    if settings.allowed_tools:
        argv += ["--allowedTools", ",".join(settings.allowed_tools)]
    if settings.disallowed_tools:
        argv += ["--disallowedTools", ",".join(settings.disallowed_tools)]
    if settings.max_turns is not None:
        argv += ["--max-turns", str(settings.max_turns)]
    return argv


def _render_codex_argv(settings: RunKindSettings, cwd: str) -> list[str]:
    # Codex's sandbox cannot enforce per-tool allowlists (e.g. Bash(uv run:*)) or disable shell execution
    # while allowing workspace edits; fail closed rather than silently dropping restrictions.
    if settings.allowed_tools:
        raise ValueError(
            "codex adapter cannot enforce allowed_tools restrictions; clear allowed_tools or use claude or opencode"
        )
    unenforced_denies = sorted(set(settings.disallowed_tools) - _WEB_TOOLS)
    if unenforced_denies:
        joined = ", ".join(unenforced_denies)
        raise ValueError(
            f"codex adapter cannot enforce disallowed_tools ({joined}); clear them or use claude, grok, or opencode"
        )
    if settings.max_turns is not None:
        raise ValueError("codex adapter does not support max_turns; clear max_turns or use claude or grok")
    sandbox = _CODEX_SANDBOX_BY_PERMISSION[settings.permission_mode]
    argv = ["codex", "exec", "--json", "--ephemeral", "--sandbox", sandbox]
    if cwd:
        argv += ["-C", cwd]
    if (_WEB_TOOLS & set(settings.disallowed_tools)) or settings.permission_mode != "bypassPermissions":
        argv += ["-c", 'web_search="disabled"']
    if settings.model:
        argv += ["--model", settings.model]
    argv.append("-")
    return argv


def _render_grok_argv(settings: RunKindSettings, prompt_path: str, cwd: str) -> list[str]:
    # Grok's `--allow` grants approval without disabling external compat settings or MCP servers;
    # fail closed when an exclusive allowlist is requested instead of silently allowing unlisted tools.
    if settings.allowed_tools:
        raise ValueError(
            "grok adapter cannot enforce exclusive allowed_tools restrictions; "
            "clear allowed_tools or use claude or opencode"
        )
    # `--prompt-file` is already single-turn headless mode (mutually exclusive with `-p`/`--single`).
    # `streaming-messages-json` emits message-shaped records with turn counts and costs.
    argv = ["grok", "--output-format", "streaming-messages-json", "--prompt-file", prompt_path, "--no-memory"]
    if cwd:
        argv += ["--cwd", cwd]
    if settings.model:
        argv += ["--model", settings.model]
    argv += ["--permission-mode", settings.permission_mode]
    if settings.disallowed_tools:
        argv.append("--no-subagents")
        if _WEB_TOOLS & set(settings.disallowed_tools):
            argv.append("--disable-web-search")
        whole_denies = [rule.strip() for rule in settings.disallowed_tools if "(" not in rule]
        if whole_denies:
            argv += ["--disallowed-tools", ",".join(whole_denies)]
        for rule in settings.disallowed_tools:
            argv += ["--deny", rule]
    if settings.max_turns is not None:
        argv += ["--max-turns", str(settings.max_turns)]
    return argv


def _parse_bash_rule(rule: str) -> tuple[str, bool] | None:
    """Return `(pattern, is_prefix)` for `Bash(...)` rules; exact rules never widen to a wildcard."""
    match = _BASH_PATTERN_RE.match(rule.strip())
    if match is None:
        return None
    inner = match.group(1).strip()
    if not inner:
        return None
    if inner.endswith((":*", " *")):
        prefix = inner[:-2].strip()
        return (prefix, True) if prefix else None
    return (inner, False)


_OPENCODE_EXPLICIT_DENY_TOOLS: tuple[str, ...] = (
    "external_directory",
    "read",
    "edit",
    "glob",
    "grep",
    "list",
    "bash",
    "webfetch",
    "websearch",
    "task",
    "question",
    "todowrite",
    "skill",
    "plan_enter",
    "plan_exit",
)


def _opencode_permission_config(settings: RunKindSettings) -> dict[str, Any]:
    """Translate `RunKindSettings` into OpenCode's `permission` policy, failing closed on unknown rules.

    OpenCode evaluates permission patterns last-match-wins, so every built-in tool starts explicitly
    denied (overriding any pre-existing user config keys) and explicit `bash` deny rules are always
    emitted after all `bash` allow rules (popping any earlier identical key before re-inserting).
    """
    if settings.max_turns is not None:
        raise ValueError("opencode adapter does not support max_turns; clear max_turns or use claude or grok")

    # Deny everything by default, including every built-in tool explicitly so user config keys cannot survive merge.
    permissions: dict[str, Any] = {"*": "deny", **dict.fromkeys(_OPENCODE_EXPLICIT_DENY_TOOLS, "deny")}

    allow_all_defaults = not settings.allowed_tools
    bash_default = "deny"
    if allow_all_defaults:
        if settings.permission_mode == "plan":
            permissions.update({"read": "allow", "glob": "allow", "grep": "allow", "list": "allow"})
        else:
            permissions.update(
                {
                    "read": "allow",
                    "glob": "allow",
                    "grep": "allow",
                    "list": "allow",
                    "edit": "allow",
                    "webfetch": "allow",
                    "websearch": "allow",
                }
            )
            bash_default = "allow"

    bash_allow_rules: list[tuple[str, bool]] = []
    bash_deny_rules: list[tuple[str, bool]] = []
    bash_denied_all = settings.permission_mode == "plan"

    for rule in settings.allowed_tools:
        if rule in _OPENCODE_TOOL_MAP:
            mapped = _OPENCODE_TOOL_MAP[rule]
            if settings.permission_mode == "plan" and mapped in ("edit", "bash"):
                continue
            if mapped == "bash":
                bash_default = "allow"
            else:
                permissions[mapped] = "allow"
            continue
        bash_rule = _parse_bash_rule(rule)
        if bash_rule is not None:
            if settings.permission_mode != "plan":
                bash_allow_rules.append(bash_rule)
            continue
        raise ValueError(f"opencode adapter cannot translate allowed_tools rule {rule!r}")

    for rule in settings.disallowed_tools:
        if rule in _OPENCODE_TOOL_MAP:
            mapped = _OPENCODE_TOOL_MAP[rule]
            if mapped == "bash":
                bash_denied_all = True
            else:
                permissions[mapped] = "deny"
            continue
        bash_rule = _parse_bash_rule(rule)
        if bash_rule is not None:
            bash_deny_rules.append(bash_rule)
            continue
        raise ValueError(f"opencode adapter cannot translate disallowed_tools rule {rule!r}")

    if bash_denied_all:
        permissions["bash"] = "deny"
    elif bash_allow_rules or bash_deny_rules:
        bash_rules: dict[str, str] = {"*": bash_default}
        for pattern, is_prefix in bash_allow_rules:
            bash_rules[pattern] = "allow"
            if is_prefix:
                bash_rules[f"{pattern} *"] = "allow"
        # Pop before setting so any previously inserted allow key moves to the end after broader allows.
        for pattern, is_prefix in bash_deny_rules:
            targets = (pattern, f"{pattern} *") if is_prefix else (pattern,)
            for target in targets:
                bash_rules.pop(target, None)
                bash_rules[target] = "deny"
        permissions["bash"] = bash_rules
    elif bash_default == "allow":
        permissions["bash"] = "allow"
    else:
        permissions["bash"] = "deny"

    if settings.permission_mode == "plan":
        permissions["edit"] = "deny"
        permissions["bash"] = "deny"

    return permissions


def _render_opencode_argv(settings: RunKindSettings, cwd: str, *, agent_name: str = _OPENCODE_AGENT_NAME) -> list[str]:
    # Validate permissions eagerly so render_argv fails closed even when called standalone.
    _opencode_permission_config(settings)
    # Dedicated primary agent + `--pure` ensures built-in/project agent definitions and plugins cannot override policy.
    argv = ["opencode", "run", "--format", "json", "--pure", "--agent", agent_name]
    if cwd:
        argv += ["--dir", cwd]
    if settings.model:
        argv += ["--model", settings.model]
    if settings.permission_mode == "bypassPermissions" and not settings.allowed_tools and not settings.disallowed_tools:
        argv.append("--auto")
    return argv


def render_argv(
    harness: HarnessConfig,
    settings: RunKindSettings,
    prompt: str,
    prompt_path: str,
    *,
    cwd: str = "",
    opencode_agent: str = _OPENCODE_AGENT_NAME,
) -> list[str]:
    """The concrete argv for one run (adapter flags or substituted custom template)."""
    _ = prompt  # Prompts travel over stdin or prompt_path, never interpolated directly into argv.
    provider = effective_provider(harness)
    if provider == "custom":
        return _render_custom_argv(harness.command, harness, settings, {"prompt_path": prompt_path, "cwd": cwd})
    if provider == "claude" and _has_custom_arg_templates(harness):
        values = {"prompt_path": prompt_path, "cwd": cwd}
        return [
            *_render_custom_argv(LEGACY_CLAUDE_COMMAND, harness, settings, values),
            *_claude_isolation_args(settings),
        ]
    match provider:
        case "claude":
            return _render_claude_argv(settings)
        case "codex":
            return _render_codex_argv(settings, cwd)
        case "grok":
            return _render_grok_argv(settings, prompt_path, cwd)
        case "opencode":
            return _render_opencode_argv(settings, cwd, agent_name=opencode_agent)
    raise AssertionError(f"unhandled provider {provider!r}")


def render_env(
    harness: HarnessConfig,
    settings: RunKindSettings,
    *,
    cwd: str = "",
    base_environ: Mapping[str, str] | None = None,
    opencode_agent: str = _OPENCODE_AGENT_NAME,
) -> dict[str, str]:
    """Explicit provider-specific environment overrides to layer onto `tree.minimal_env()`."""
    source = os.environ if base_environ is None else base_environ
    provider = effective_provider(harness)
    overrides: dict[str, str] = {}
    for key in _PROVIDER_ENV_ALLOWLIST[provider]:
        if key not in source:
            continue
        value = source[key]
        if key in _PROVIDER_URL_ENV_KEYS:
            parts = urlsplit(value)
            if parts.username is not None or parts.password is not None or "@" in parts.netloc:
                raise ValueError(f"{key} must not contain embedded credentials")
        overrides[key] = value
    if provider == "opencode":
        permissions = _opencode_permission_config(settings)
        overrides["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
        overrides["OPENCODE_CONFIG_CONTENT"] = json.dumps(
            {
                "permission": permissions,
                "agent": {opencode_agent: {"mode": "primary", "permission": permissions}},
            }
        )
        if cwd:
            overrides["PWD"] = cwd
    return overrides


def render_stdin(
    harness: HarnessConfig,
    prompt: str,
    prompt_path: str,
    *,
    cwd: str = "",
) -> bytes | None:
    """Bytes written to the subprocess stdin, or None when the provider reads its prompt from a file."""
    provider = effective_provider(harness)
    if provider in _FILE_PROMPT_PROVIDERS:
        return None
    if harness.stdin is None or harness.stdin == "":
        return None
    return _fill(harness.stdin, {"prompt": prompt, "prompt_path": prompt_path, "cwd": cwd}).encode("utf-8")


def subscription_command(
    provider: ProviderRoute,
    executable: str,
    settings: RunKindSettings,
    prompt: str,
    prompt_path: str,
    *,
    review: bool = False,
) -> tuple[list[str], bytes | None]:
    """Launch a native account without custom profiles or provider endpoint overrides."""
    if provider == "claude":
        if review:
            review_settings = RunKindSettings(
                model=settings.model, permission_mode="plan", max_turns=settings.max_turns
            )
            return (
                _render_claude_argv(
                    review_settings,
                    executable=executable,
                    setting_sources="",
                    disable_tools=True,
                    extra_args=("--mcp-config", '{"mcpServers":{}}', "--safe-mode", "--no-session-persistence"),
                ),
                prompt.encode(),
            )
        sub_settings = settings.model_copy(
            update={"disallowed_tools": list(dict.fromkeys([*settings.disallowed_tools, "Agent", "Task"]))}
        )
        return (
            _render_claude_argv(
                sub_settings,
                executable=executable,
                setting_sources="user",
                extra_args=("--mcp-config", '{"mcpServers":{}}'),
            ),
            prompt.encode(),
        )
    if provider == "codex":
        return [
            executable,
            "-a",
            "never",
            "-c",
            'model_provider="openai"',
            "-c",
            "mcp_servers={}",
            "-c",
            "sandbox_workspace_write.network_access=false",
            "-c",
            "sandbox_workspace_write.writable_roots=[]",
            "--disable",
            "multi_agent",
            "--disable",
            "multi_agent_v2",
            *(["--disable", "shell_tool"] if review or "Bash" in settings.disallowed_tools else []),
            *(["--disable", "apps", "-c", 'web_search="disabled"'] if review else []),
            "exec",
            "--ephemeral",
            *(["--ignore-user-config", "--skip-git-repo-check"] if review else []),
            *(["--model", settings.model] if review and settings.model else []),
            "--sandbox",
            "read-only" if review else "workspace-write",
            "--json",
            "-",
        ], prompt.encode()
    return [
        executable,
        "--prompt-file",
        prompt_path,
        "--output-format",
        "streaming-messages-json" if review else "streaming-json",
        "--permission-mode",
        "plan" if review else "acceptEdits",
        "--no-subagents",
        "--disable-web-search",
        "--no-memory",
        *(
            [
                "--tools",
                "todo_write",
                "--disallowed-tools",
                "todo_write,search_tool,use_tool",
                "--deny",
                "MCPTool",
                "--no-auto-update",
                "--sandbox",
                "strict",
            ]
            if review
            else ["--tools", "Read,Edit,Write,Glob,Grep"]
            if "Bash" in settings.disallowed_tools
            else []
        ),
        *(["--model", settings.model] if review and settings.model else []),
        *(["--max-turns", str(settings.max_turns)] if review and settings.max_turns is not None else []),
    ], None


def _fill(template: str, values: Mapping[str, str]) -> str:
    """Replace `{name}` for known names only, in one pass so a value is never scanned for placeholders itself."""
    return _PLACEHOLDER.sub(lambda match: values.get(match[1], match[0]), template)


# --- redaction ---


def collect_runtime_secrets(*envs: Mapping[str, str]) -> tuple[str, ...]:
    """Extract opaque credential values from environment mappings (longest first) for literal redaction."""
    found: set[str] = set()
    for mapping in envs:
        for key, value in mapping.items():
            if not _is_secret_key(key):
                continue
            stripped = value.strip()
            if len(stripped) >= _MIN_RUNTIME_SECRET_LEN:
                found.add(stripped)
    return tuple(sorted(found, key=len, reverse=True))


def redact_text(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    """Replace runtime secret literals and recognizable tokens, API keys, passwords, and URL credentials."""
    redacted = text
    # Longest first, so a secret that contains another is never left half-replaced.
    for secret in sorted(set(extra_secrets), key=len, reverse=True):
        if len(secret) >= _MIN_RUNTIME_SECRET_LEN and secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    for pattern, replacement in _SECRET_VALUE_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    for key_pattern in _NAMED_SECRET_PREFIXES:
        redacted = _redact_named_values(key_pattern, redacted)
    return redacted


def _redact_value(value: JsonValue, extra_secrets: tuple[str, ...]) -> JsonValue:
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, list):
        return [_redact_value(item, extra_secrets) for item in value]
    if isinstance(value, dict):
        return {
            key: ("[REDACTED]" if _is_secret_key(key) else _redact_value(inner, extra_secrets))
            for key, inner in value.items()
        }
    return value


def redact_record(record: Mapping[str, JsonValue], *, extra_secrets: Iterable[str] = ()) -> dict[str, JsonValue]:
    """Recursively redact credential-bearing keys (snake/kebab/camelCase), runtime secrets, and secret patterns."""
    secrets = tuple(sorted({s for s in extra_secrets if len(s) >= _MIN_RUNTIME_SECRET_LEN}, key=len, reverse=True))
    return {
        key: ("[REDACTED]" if _is_secret_key(key) else _redact_value(value, secrets)) for key, value in record.items()
    }


# --- transcript parsing and normalization ---


class RunResult(BaseModel):
    """The `result` record of a stream-json transcript."""

    is_error: bool = False
    subtype: str | None = None
    result: str | None = None
    cost_usd: float | None = Field(None, json_schema_extra=ui(unit="USD"))
    turns: int | None = None
    duration_ms: int | None = Field(None, json_schema_extra=ui(format="duration"))
    session_id: str | None = None


def parse_record(line: str) -> dict[str, JsonValue] | None:
    """One stream-json line as a dict; None for blank or non-JSON lines (the CLI may print warnings)."""
    stripped = line.strip()
    if not stripped.startswith("{"):
        return None
    try:
        record = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def _normalize_codex_record(record: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
    kind = record.get("type")
    if kind == "thread.started":
        out: dict[str, JsonValue] = {"type": "system", "subtype": "init", "provider": "codex"}
        if isinstance(record.get("thread_id"), str):
            out["session_id"] = record["thread_id"]
        return [out]
    if kind == "item.completed":
        item = record.get("item")
        if not isinstance(item, dict):
            return []
        item_type = item.get("type")
        if item_type == "agent_message" and isinstance(item.get("text"), str):
            return [{"type": "assistant", "message": {"content": [{"type": "text", "text": item["text"]}]}}]
        if item_type == "command_execution":
            command = item.get("command") if isinstance(item.get("command"), str) else ""
            records: list[dict[str, JsonValue]] = [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]},
                }
            ]
            exit_code = item.get("exit_code")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
                output = item.get("aggregated_output")
                detail = output if isinstance(output, str) and output else f"exit code {exit_code}"
                records.append(
                    {
                        "type": "user",
                        "message": {"content": [{"type": "tool_result", "is_error": True, "content": detail}]},
                    }
                )
            return records
        if item_type == "file_change":
            changes = item.get("changes")
            paths = [
                change["path"]
                for change in (changes if isinstance(changes, list) else [])
                if isinstance(change, dict) and isinstance(change.get("path"), str)
            ]
            edits: list[JsonValue] = [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": path}} for path in paths or [""]
            ]
            return [{"type": "assistant", "message": {"content": edits}}]
        if item_type == "mcp_tool_call":
            tool_name = item.get("tool") if isinstance(item.get("tool"), str) else "mcp"
            args = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            return [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": tool_name, "input": args}]}}
            ]
        return []
    if kind == "turn.completed":
        return [{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1}]
    if kind in ("turn.failed", "error"):
        error = record.get("error")
        message = (
            error.get("message")
            if isinstance(error, dict)
            else error
            if isinstance(error, str) and error
            else record.get("message")
        )
        return [
            {
                "type": "result",
                "subtype": str(kind),
                "is_error": True,
                "result": message if isinstance(message, str) else "codex execution failed",
            }
        ]
    return []


def _extract_opencode_error(record: Mapping[str, JsonValue]) -> str:
    error = record.get("error")
    if isinstance(error, dict):
        direct = error.get("message")
        if isinstance(direct, str) and direct:
            return direct
        data = error.get("data")
        if isinstance(data, dict):
            nested = data.get("message")
            if isinstance(nested, str) and nested:
                return nested
    message = record.get("message")
    return message if isinstance(message, str) and message else "opencode execution failed"


def _normalize_grok_record(record: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
    kind = record.get("type")
    if kind in ("system", "assistant", "user", "result"):
        return [dict(record)]
    if kind == "text":
        text = record.get("content") if isinstance(record.get("content"), str) else record.get("text")
        if isinstance(text, str) and text:
            return [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]
        return []
    if kind == "tool_call":
        name = record.get("name") if isinstance(record.get("name"), str) else record.get("tool")
        tool_name = name if isinstance(name, str) and name else "tool"
        raw_input = record.get("arguments") if "arguments" in record else record.get("input")
        tool_input: dict[str, JsonValue] = dict(raw_input) if isinstance(raw_input, dict) else {}
        return [
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": tool_name, "input": tool_input}]},
            }
        ]
    if kind == "tool_result":
        content = record.get("content") if "content" in record else record.get("output")
        detail = content if isinstance(content, str) else json.dumps(content) if content is not None else ""
        return [
            {
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "is_error": bool(record.get("is_error")), "content": detail}]
                },
            }
        ]
    if kind == "end":
        is_error = bool(record.get("is_error"))
        out: dict[str, JsonValue] = {
            "type": "result",
            "subtype": "error" if is_error else "success",
            "is_error": is_error,
        }
        for src_key, dst_key in (
            ("num_turns", "num_turns"),
            ("turns", "num_turns"),
            ("total_cost_usd", "total_cost_usd"),
            ("cost_usd", "total_cost_usd"),
            ("duration_ms", "duration_ms"),
        ):
            val = record.get(src_key)
            if isinstance(val, int | float) and not isinstance(val, bool) and dst_key not in out:
                out[dst_key] = val
        return [out]
    if kind == "error":
        message = record.get("message") or record.get("error")
        return [
            {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "result": message if isinstance(message, str) else "grok execution failed",
            }
        ]
    return [dict(record)]


class TranscriptNormalizer:
    """Stateful stream normalizer that translates provider JSONL, totals multi-step cost, and redacts secrets."""

    def __init__(self, provider: HarnessProvider = "claude", *, extra_secrets: Iterable[str] = ()) -> None:
        self.provider = provider
        self._extra_secrets = tuple(
            sorted({s for s in extra_secrets if len(s) >= _MIN_RUNTIME_SECRET_LEN}, key=len, reverse=True)
        )
        self._opencode_cost_usd: float = 0.0
        self._opencode_has_cost: bool = False
        self._opencode_steps: int = 0
        self._opencode_reported_steps: int = 0
        self._opencode_session_id: str | None = None
        self._opencode_text: str | None = None
        self._codex_message: str | None = None
        self._codex_turns: int = 0
        self._codex_session_id: str | None = None
        self._grok_result: str | None = None
        self._grok_text: str = ""

    def feed(self, record: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
        # Redact structured keys BEFORE translation so any error/output objects serialized into strings
        # during normalization cannot preserve raw credential values.
        cleaned = redact_record(record, extra_secrets=self._extra_secrets)
        raw = self._translate(cleaned)
        return [redact_record(item, extra_secrets=self._extra_secrets) for item in raw]

    def finish(self, *, ok: bool = True) -> list[dict[str, JsonValue]]:
        """The totals of steps no result reported yet, when the stream closes; `ok` is whether the run succeeded."""
        if self.provider == "opencode" and self._opencode_steps > self._opencode_reported_steps:
            if ok:
                closing = self._build_opencode_result(result_text=self._opencode_text)
            else:
                closing = self._build_opencode_result(subtype="error", is_error=True)
            return [redact_record(closing, extra_secrets=self._extra_secrets)]
        return []

    def _build_opencode_result(
        self, *, subtype: str = "success", is_error: bool = False, result_text: str | None = None
    ) -> dict[str, JsonValue]:
        self._opencode_reported_steps = self._opencode_steps
        result: dict[str, JsonValue] = {
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
        }
        if result_text is not None:
            result["result"] = result_text
        if self._opencode_steps > 0:
            result["num_turns"] = self._opencode_steps
        if self._opencode_session_id is not None:
            result["session_id"] = self._opencode_session_id
        if self._opencode_has_cost:
            result["total_cost_usd"] = round(self._opencode_cost_usd, 10)
        return result

    def _normalize_opencode(self, record: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
        kind = record.get("type")
        raw_session = record.get("sessionID")
        if isinstance(raw_session, str) and raw_session:
            self._opencode_session_id = raw_session
        raw_part = record.get("part")
        part: dict[str, JsonValue] = raw_part if isinstance(raw_part, dict) else {}
        if kind == "step_start":
            if self._opencode_steps > 0:
                return []
            out: dict[str, JsonValue] = {"type": "system", "subtype": "init", "provider": "opencode"}
            if self._opencode_session_id is not None:
                out["session_id"] = self._opencode_session_id
            return [out]
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                # The text after the last tool call is the run's answer, such as a review verdict.
                self._opencode_text = text
                return [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]
            return []
        if kind == "tool_use":
            self._opencode_text = None
            raw_tool = part.get("tool")
            tool = raw_tool if isinstance(raw_tool, str) and raw_tool else "tool"
            raw_state = part.get("state")
            state: dict[str, JsonValue] = raw_state if isinstance(raw_state, dict) else {}
            raw_input = state.get("input")
            tool_input: dict[str, JsonValue] = raw_input if isinstance(raw_input, dict) else {}
            records: list[dict[str, JsonValue]] = [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": tool, "input": tool_input}]}}
            ]
            if state.get("status") == "error":
                detail = state.get("error") or state.get("output") or "tool error"
                content_text = detail if isinstance(detail, str) else json.dumps(detail)
                records.append(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "is_error": True,
                                    "content": content_text,
                                }
                            ]
                        },
                    }
                )
            return records
        if kind == "step_finish":
            self._opencode_steps += 1
            cost = part.get("cost")
            if isinstance(cost, int | float) and not isinstance(cost, bool):
                self._opencode_cost_usd += float(cost)
                self._opencode_has_cost = True
            if part.get("reason") != "stop":
                return []
            return [self._build_opencode_result(result_text=self._opencode_text)]
        if kind == "error":
            return [
                self._build_opencode_result(subtype="error", is_error=True, result_text=_extract_opencode_error(record))
            ]
        return []

    def _translate(self, record: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
        if self.provider in ("claude", "custom"):
            return [dict(record)]
        if self.provider == "codex":
            # Codex's turn record carries no text; its last agent message is the run's result (a review verdict).
            self._codex_message = codex_message(record) or self._codex_message
            translated = _normalize_codex_record(record)
            for item in translated:
                if item.get("type") == "system" and isinstance(item.get("session_id"), str):
                    self._codex_session_id = str(item["session_id"])
                if item.get("type") != "result":
                    continue
                if str(record.get("type")).startswith("turn."):
                    self._codex_turns += 1
                if self._codex_turns:
                    item["num_turns"] = self._codex_turns
                if self._codex_session_id is not None:
                    item["session_id"] = self._codex_session_id
                if item.get("is_error") is False and self._codex_message is not None:
                    item["result"] = self._codex_message
            return translated
        if self.provider == "opencode":
            return self._normalize_opencode(record)
        if self.provider == "grok":
            # Grok's closing `end` record carries totals but no text. Its verdict is an earlier result's, or else
            # the text streamed since the last tool call (`streaming-json` streams text in pieces).
            kind = record.get("type")
            if kind in ("tool_call", "tool_result"):
                self._grok_text = ""
            translated = _normalize_grok_record(record)
            for item in translated:
                text = item.get("result")
                if item.get("type") == "result" and item.get("is_error") is False and isinstance(text, str) and text:
                    self._grok_result = text
                elif kind == "end" and item.get("is_error") is False and (self._grok_result or self._grok_text):
                    item["result"] = self._grok_result or self._grok_text
            if kind == "text":
                streamed = record.get("content") if isinstance(record.get("content"), str) else record.get("text")
                self._grok_text += streamed if isinstance(streamed, str) else ""
            return translated
        return [dict(record)]


def normalize_record(
    record: Mapping[str, JsonValue], provider: HarnessProvider = "claude"
) -> list[dict[str, JsonValue]]:
    """Translate and redact a single native provider JSONL event into canonical stream-json records."""
    return TranscriptNormalizer(provider).feed(record)


def _text(value: JsonValue) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_text(item) for item in value)
    if isinstance(value, dict):
        inner = value.get("text") if "text" in value else value.get("content")
        return _text(inner) if inner is not None else ""
    return ""


def _one_line(text: str, limit: int = 240) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _tool_target(arguments: JsonValue) -> str:
    """What a tool call acts on: a file, a search pattern, or a command."""
    if not isinstance(arguments, dict):
        return ""
    for key in ("file_path", "pattern", "command"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def describe_record(record: Mapping[str, JsonValue]) -> list[str]:
    """Human log lines for one transcript record."""
    kind = record.get("type")
    if kind == "system" and record.get("subtype") == "init":
        model = record.get("model") or record.get("provider") or "?"
        return [f"agent: session started (model {model})"]
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = content if isinstance(content, list) else []
    if kind == "assistant":
        lines: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                lines.append(f"agent: {_one_line(_text(block.get('text')))}")
            elif block.get("type") == "tool_use":
                lines.append(f"tool: {block.get('name')} {_one_line(_tool_target(block.get('input')), 160)}".rstrip())
        return lines
    if kind == "user":
        errors = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error")]
        return [f"tool error: {_one_line(_text(block.get('content')))}" for block in errors]
    if kind == "result":
        result = result_of(record)
        cost = f"${result.cost_usd:.4f}" if result.cost_usd is not None else "cost n/a"
        return [f"result: {result.subtype or 'done'}, {cost}, {result.turns} turns, {result.duration_ms} ms"]
    return []


def result_of(record: Mapping[str, JsonValue]) -> RunResult:
    def number(key: str) -> float | None:
        value = record.get(key)
        return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None

    turns = number("num_turns")
    duration = number("duration_ms")
    subtype = record.get("subtype")
    result = record.get("result")
    session = record.get("session_id")
    return RunResult(
        is_error=bool(record.get("is_error")),
        subtype=subtype if isinstance(subtype, str) else None,
        result=result if isinstance(result, str) else None,
        cost_usd=number("total_cost_usd") if number("total_cost_usd") is not None else number("cost_usd"),
        turns=int(turns) if turns is not None else None,
        duration_ms=int(duration) if duration is not None else None,
        session_id=session if isinstance(session, str) else None,
    )


def codex_message(record: Mapping[str, JsonValue]) -> str | None:
    """Final assistant messages in Codex exec's JSON stream."""
    item = record.get("item")
    if record.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
        text = item.get("text")
        return text if isinstance(text, str) else None
    return None
