"""Keep direct remote mutations confined to the broker and its GitHub transport."""

import ast
import re
from pathlib import Path
from textwrap import indent

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src" / "forge_dashboard"
_BROKER = Path("write_broker.py")
_CLIENT = Path("github/client.py")
_MODEL_CLIENT = Path("process/delegate_model.py")
_REMOTE_GIT = {"push", "send-pack"}
_HTTP_MUTATIONS = {"post", "put", "patch", "delete", "mutate", "_write"}
_HTTP_VERBS = {"POST", "PUT", "PATCH", "DELETE"}
_COMMAND_RUNNERS = {
    "run",
    "call",
    "stream",
    "spawn",
    "Popen",
    "check_call",
    "check_output",
    "system",
    "create_subprocess_exec",
    "create_subprocess_shell",
}
_SHELL_WRITE = re.compile(r"\b(?:git(?:\s+-\S+\s+\S+)*\s+(?:push|send-pack)|gh\s+(?:pr|issue|api))\b")


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _strings(node: ast.AST) -> set[str]:
    return {child.value for child in ast.walk(node) if isinstance(child, ast.Constant) and isinstance(child.value, str)}


def _direct_write(node: ast.AST, path: Path) -> bool:
    if isinstance(node, ast.Attribute) and _name(node) in _HTTP_MUTATIONS:
        local = {
            (Path("cli.py"), "_client", "post"),
            (Path("services/projects.py"), "self", "put"),
            (Path("services/scheduler.py"), "self", "_write"),
        }
        if (path, _name(node.value), node.attr) in local or (_name(node.value) == "_projects" and node.attr == "put"):
            return False
        if isinstance(node.value, ast.Call) and _name(node.value.func) == "make_patch" and node.attr == "patch":
            return False
        return path not in {_BROKER, _CLIENT}
    if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
        program = _strings(node.elts[0])
        args = _strings(node)
        if "git" in program and args & _REMOTE_GIT:
            return path != _BROKER
        if "gh" in program:
            return args != {"gh", "auth", "token"}
    if not isinstance(node, ast.Call):
        return False
    args = set().union(*(_strings(arg) for arg in (*node.args, *node.keywords)))
    func = node.func
    name = _name(func)
    if name in {"run", "output"} and isinstance(func, ast.Attribute) and _name(func.value) == "gitops":
        return path != _BROKER and bool(args & _REMOTE_GIT)
    if (
        path != _BROKER
        and name in _COMMAND_RUNNERS
        and (any(_SHELL_WRITE.search(arg) for arg in args) or ("git" in args and args & _REMOTE_GIT))
    ):
        return True
    return name in {"request", "_send"} and bool(args & _HTTP_VERBS) and path != _CLIENT


def _violations(source: str, path: Path) -> list[int]:
    nodes = list(ast.walk(ast.parse(source)))
    # The built-in model transport can POST only to its fixed inference endpoint.
    model_requests = {
        node.func
        for node in nodes
        if path == _MODEL_CLIENT
        and isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "post"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "https://api.anthropic.com/v1/messages"
    }
    return sorted(
        {
            node.lineno
            for node in nodes
            if isinstance(node, ast.expr) and node not in model_requests and _direct_write(node, path)
        }
    )


def test_dashboard_source_has_no_unbrokered_remote_writes() -> None:
    found = [
        f"{relative}:{line}"
        for path in sorted(_SRC.rglob("*.py"))
        for relative in (path.relative_to(_SRC),)
        for line in _violations(path.read_text(encoding="utf-8"), relative)
    ]
    assert not found, f"remote writes outside the broker: {', '.join(found)}"


def test_model_transport_exception_only_allows_the_fixed_messages_endpoint() -> None:
    source = (
        'client.post("https://api.anthropic.com/v1/messages", json=payload)\n'
        'client.post("https://api.github.com/repos/o/r/issues", json=payload)\n'
        "client.post(destination, json=payload)\n"
    )
    assert _violations(source, _MODEL_CLIENT) == [2, 3]


@pytest.mark.parametrize(
    "planted",
    [
        'await gitops.run(repo, "push", "origin", "main")',
        'await context.run(["git", "-C", str(repo), "push", "--", remote, branch], repo)',
        'commands = ("git", "send-pack", destination)',
        'send = api.post\nawait send("/repos/o/r/pulls", payload)',
        'await client.patch("/repos/o/r/issues/1", body)',
        'await httpx.request("POST", f"{root}/repos/o/r/pulls")',
        'await tree.run(["gh", "pr", "create"], repo)',
        'await asyncio.create_subprocess_exec("git", "push", "origin", "main")',
        'subprocess.run("git -C /repo push origin main", shell=True)',
        'subprocess.call("git push origin main", shell=True)',
    ],
)
def test_source_scan_catches_planted_writes(planted: str) -> None:
    assert _violations(f"async def bypass():\n{indent(planted, '    ')}", Path("services/planted.py")) == [2]
