"""Exercise the real Council process boundary without using provider credentials or networking."""

import asyncio
import json
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import pytest

from forge_dashboard.core.service import ActionError
from forge_dashboard.process import council_proxy, tree
from forge_dashboard.process.council_model import council_text
from forge_dashboard.process.delegate_model import run_subscription_issue
from forge_dashboard.process.sandbox import Sandbox
from forge_dashboard.services.automation import ModelDispatch


@pytest.fixture
async def council_sandbox() -> Sandbox:
    try:
        return await Sandbox.require()
    except ActionError as error:
        pytest.skip(error.message)


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        ('```json\n{"done":"Edited the fixture"}\n```', "success"),
        ('{"done":"Ambiguous reply","command":"false"}', "invalid agent response"),
        (None, "timeout"),
    ],
)
async def test_issue_subscription_accepts_only_one_structured_decision(
    tmp_path: Path, reply: str | None, outcome: str
) -> None:
    async def complete(prompt: str) -> str:
        assert "exactly one JSON object" in prompt
        if reply is None:
            raise TimeoutError
        return reply

    lines: list[str] = []
    result = await run_subscription_issue(
        Sandbox("unused"),
        tmp_path,
        "fixture",
        lines.append,
        model="sonnet",
        max_turns=1,
        timeout_s=10,
        complete=complete,
    )
    assert result.ok is (outcome == "success")
    assert result.timed_out is (outcome == "timeout")
    assert len(lines) == 2 and json.loads(lines[-1])["subtype"] == outcome


async def test_windows_rejects_the_unix_proxy_before_opening_sockets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(OSError, match="Council proxy requires Unix-domain sockets"):
        async with council_proxy.provider_proxy(tmp_path / "provider.sock"):
            pytest.fail("Windows must reject the proxy before starting a server")
    reader = AsyncMock(spec=asyncio.StreamReader)
    writer = AsyncMock(spec=asyncio.StreamWriter)
    with pytest.raises(OSError, match="Council proxy requires Unix-domain sockets"):
        await council_proxy._forward(reader, writer)


async def test_native_council_call_has_no_workspace_or_network_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, council_sandbox: Sandbox
) -> None:
    home = tmp_path / "home"
    settings = home / ".claude"
    settings.mkdir(parents=True)
    (settings / ".credentials.json").write_text("fixture", encoding="utf-8")
    private = home / "private.txt"
    private.touch()
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    monkeypatch.setattr("forge_dashboard.process.council_model.Path.home", lambda: home)
    harness = tmp_path / "fixture-model"
    harness.write_text(
        rf"""#!/usr/bin/python3
import json, os, socket, sys
from pathlib import Path
assert sys.argv[sys.argv.index("--tools") + 1] == ""
assert "--safe-mode" in sys.argv and "--strict-mcp-config" in sys.argv
assert sys.stdin.read() == "Mock issue body"
assert not Path({str(private)!r}).exists()
assert list(Path.cwd().iterdir()) == [Path.cwd() / ".git"]
assert (Path.home() / ".claude" / ".credentials.json").read_text() == "fixture"
assert not os.access(Path.home() / ".claude" / ".credentials.json", os.W_OK)
assert not os.access(Path.cwd(), os.W_OK)
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=0.5)
except OSError:
    pass
else:
    raise AssertionError("unexpected localhost connection")
with socket.create_connection(("127.0.0.1", 18080), timeout=2) as proxy:
    proxy.sendall(b"CONNECT github.com:443 HTTP/1.1\r\n\r\n")
    assert proxy.recv(4096).startswith(b"HTTP/1.1 403")
print(json.dumps({{"type": "result", "result": "fixture findings"}}))
""",
        encoding="utf-8",
    )
    harness.chmod(0o700)
    confirmed = False

    async def confirm() -> None:
        nonlocal confirmed
        confirmed = True

    with listener, (tmp_path / "lease").open("wb") as lease:
        dispatch = ModelDispatch("claude", str(harness), (lease.fileno(),), confirm)
        async with asyncio.timeout(5):
            assert await council_text(council_sandbox, dispatch, model="haiku", prompt="Mock issue body") == (
                "fixture findings"
            )
    assert confirmed


async def test_proxy_only_dials_the_provider_and_relays_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("Test requires asyncio Unix-domain sockets")
    opened: list[tuple[str, int]] = []
    connect = asyncio.open_connection

    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(await reader.read(64))
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])

    async def redirected(host: str, destination_port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        opened.append((host, destination_port))
        return await connect("127.0.0.1", port)

    monkeypatch.setattr(asyncio, "open_connection", redirected)
    with TemporaryDirectory(prefix="forge-council-test-", dir="/tmp") as scratch:
        proxy_path = Path(scratch) / "provider.sock"
        async with server, council_proxy.provider_proxy(proxy_path), asyncio.timeout(5):
            reader, writer = await asyncio.open_unix_connection(proxy_path)
            writer.write(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 Connection Established\r\n\r\n"
            writer.write(b"model request")
            await writer.drain()
            assert await reader.readexactly(13) == b"model request"
            writer.close()
    assert opened == [("api.anthropic.com", 443)]


async def test_council_fails_before_confirmation_without_file_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, council_sandbox: Sandbox
) -> None:
    monkeypatch.setattr("forge_dashboard.process.council_model.Path.home", lambda: tmp_path)

    async def confirm() -> None:
        pytest.fail("Missing credentials must not confirm model dispatch")

    with pytest.raises(ActionError, match="local file credentials"):
        await council_text(
            council_sandbox, ModelDispatch("claude", str(tmp_path), (), confirm), model="haiku", prompt="hi"
        )


async def test_read_only_sandbox_cannot_change_its_workspace(tmp_path: Path, council_sandbox: Sandbox) -> None:
    (tmp_path / ".git").touch()
    (tmp_path / "tracked.txt").write_text("unmodified", encoding="utf-8")
    command = council_sandbox.command(
        tmp_path, ["/bin/sh", "-c", "echo changed > tracked.txt"], writable_workspace=False
    )
    result = await tree.run(command, Path("/"), {}, timeout_s=5)
    assert not result.ok and "Read-only file system" in result.stderr
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "unmodified"
