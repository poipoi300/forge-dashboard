"""Run a tool-free Claude subscription call in a network-isolated sandbox."""

from __future__ import annotations

import tempfile
from pathlib import Path

from forge_dashboard.core.service import ActionError
from forge_dashboard.domain.harness import RunKindSettings, parse_record, result_of, subscription_command
from forge_dashboard.process import council_proxy, tree
from forge_dashboard.process.sandbox import Sandbox
from forge_dashboard.services.automation import ModelDispatch

_MODEL = Path("/run/forge-council-model")
_RELAY = Path("/run/forge-council-relay.py")
_PROXY_SOCKET = Path("/run/model-proxy.sock")


async def council_text(sandbox: Sandbox, dispatch: ModelDispatch, *, model: str, prompt: str) -> str:
    """Pass only the model prompt and an isolated subscription credential to the harness."""
    credential = Path.home() / ".claude" / ".credentials.json"
    if not credential.is_file():
        raise ActionError("Council needs a Claude subscription signed in with local file credentials", 409)
    argv, stdin = subscription_command(
        "claude", str(_MODEL), RunKindSettings(model=model, max_turns=1), prompt, "", review=True
    )
    with tempfile.TemporaryDirectory(prefix="forge-council-") as scratch:
        directory = Path(scratch)
        workspace = directory / "workspace"
        workspace.mkdir()
        (workspace / ".git").touch()
        socket = directory / "model.sock"
        async with council_proxy.provider_proxy(socket):
            command = sandbox.command(
                workspace,
                ["/usr/bin/python3", "-I", str(_RELAY), *argv],
                writable_workspace=False,
                sync_fd=dispatch.pass_fds[0] if dispatch.pass_fds else None,
                env={
                    "HTTPS_PROXY": "http://127.0.0.1:18080",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                },
                read_only={
                    Path(dispatch.executable).resolve(): _MODEL,
                    Path(council_proxy.__file__).resolve(): _RELAY,
                    credential.resolve(): Path("/tmp/home/.claude/.credentials.json"),
                    socket: _PROXY_SOCKET,
                },
            )
            await dispatch.confirm()
            result = await tree.run(
                command, Path("/"), {}, stdin=stdin, timeout_s=180, output_limit=120_000, pass_fds=dispatch.pass_fds
            )
    if not result.ok:
        raise ActionError("Council model timed out" if result.timed_out else "Council model call failed", 409)
    for line in reversed(result.stdout.splitlines()):
        record = parse_record(line)
        if record is not None and record.get("type") == "result":
            answer = result_of(record)
            if answer.result and not answer.is_error:
                return answer.result
            break
    raise ActionError("Council model returned no result", 409)
