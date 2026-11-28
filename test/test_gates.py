"""The gate registry must stay in sync with the actual hook and CI configs."""

import re
import tomllib
from pathlib import Path
from typing import Any, cast

import yaml

from forge_dashboard.gates import DETERMINISTIC_GATES, GateStage, gates_for_stage

REPO_ROOT = Path(__file__).resolve().parent.parent
FORGE_REPO = "https://github.com/poipoi300/forge"


def _precommit_config() -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")))


def _workflow() -> dict[str, Any]:
    workflow = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    return cast(dict[str, Any], yaml.safe_load(workflow.read_text(encoding="utf-8")))


def test_registry_ids_and_stages_match_precommit_config() -> None:
    config = _precommit_config()
    assert config["default_install_hook_types"] == ["pre-commit", "pre-push"]
    assert config["default_stages"] == ["pre-commit"]

    config_hooks = [
        (hook["id"], tuple(hook.get("stages", config["default_stages"])))
        for repo in config["repos"]
        for hook in repo["hooks"]
    ]
    registry_hooks = [(gate.name, (gate.stage.value,)) for gate in DETERMINISTIC_GATES]
    assert sorted(registry_hooks) == sorted(config_hooks)


def test_dashboard_language_hooks_use_the_local_toolchain() -> None:
    local_hooks = [hook for repo in _precommit_config()["repos"] if repo["repo"] == "local" for hook in repo["hooks"]]
    assert {hook["id"] for hook in local_hooks} == {"ruff-format", "ruff-check", "mypy", "biome", "tsc"}
    assert {hook["language"] for hook in local_hooks} == {"system"}


def test_push_stage_runs_forge_scanners_and_both_test_suites() -> None:
    assert {gate.name for gate in gates_for_stage(GateStage.PUSH)} == {
        "gitleaks",
        "osv-scanner",
        "semgrep",
        "tests-and-diff-coverage",
    }
    coverage = next(
        hook
        for repo in _precommit_config()["repos"]
        if repo["repo"] == FORGE_REPO
        for hook in repo["hooks"]
        if hook["id"] == "tests-and-diff-coverage"
    )
    assert coverage["args"] == ["--python", "--bun", "--bun-dir", "web"]


def test_hooks_ci_and_manifest_pin_the_same_forge_commit() -> None:
    (forge_hooks,) = [repo for repo in _precommit_config()["repos"] if repo["repo"] == FORGE_REPO]
    pin = forge_hooks["rev"]
    assert re.fullmatch(r"[0-9a-f]{40}", pin)
    assert _workflow()["jobs"]["gates"]["uses"] == f"poipoi300/forge/.github/workflows/gates.yml@{pin}"
    with (REPO_ROOT / "forge.project.toml").open("rb") as manifest_file:
        assert tomllib.load(manifest_file)["forge"]["template_revision"] == pin
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    linked_revs = set(re.findall(r"https://github\.com/poipoi300/forge/blob/([0-9a-f]{40})/AGENTS\.md#", agents))
    assert linked_revs == {pin}
    for anchor in ("a-note-from-the-maintainer", "verifying", "commits", "taste"):
        assert f"https://github.com/poipoi300/forge/blob/{pin}/AGENTS.md#{anchor}" in agents


def test_ci_runs_all_gates_with_bun_and_scanners() -> None:
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["gates"]["with"] == {"bun": True, "bun-dir": "web", "scanners": True}
    assert all(gate.ci_enforced for gate in DETERMINISTIC_GATES)


def test_tools_has_no_copied_gate_scripts() -> None:
    tools = REPO_ROOT / "tools"
    assert not any(
        (tools / script).exists() for script in ("repo_hygiene.py", "coverage_gate.sh", "stack_coverage_gate.sh")
    )
