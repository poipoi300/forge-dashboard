"""The API server entry point: what it binds, whom it serves, and what it tells the CLI."""

import asyncio
import json
import socket
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
import uvicorn
from test_cli import seed_discovery

from forge_dashboard import server
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.github.auth import AuthSource, GitHubAuth
from forge_dashboard.services import github


@pytest.mark.parametrize(
    ("host", "advertised"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("localhost", "localhost"),
        ("0.0.0.0", "127.0.0.1"),
        ("::", "127.0.0.1"),
        ("", "127.0.0.1"),
        ("::1", "[::1]"),
        ("192.168.1.5", "192.168.1.5"),
    ],
)
def test_the_server_file_advertises_an_address_a_client_on_this_computer_can_use(host: str, advertised: str) -> None:
    url, _hosts = server.server_endpoint(host, 8760, [])

    assert url == f"http://{advertised}:8760"


def test_the_served_hosts_are_loopback_the_allowed_names_and_the_advertised_address() -> None:
    _url, hosts = server.server_endpoint("192.168.1.5", 8760, ["dashboard.lan"])

    assert hosts == {"127.0.0.1", "localhost", "::1", "dashboard.lan", "192.168.1.5"}
    assert server.server_endpoint("0.0.0.0", 8760, [])[1] == {"127.0.0.1", "localhost", "::1"}


@pytest.fixture
def serve_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, Sequence[str]]]:
    calls: list[tuple[str, int, Sequence[str]]] = []

    async def record(host: str, port: int, _static: Path | None, allow_hosts: Sequence[str] = ()) -> None:
        calls.append((host, port, allow_hosts))

    monkeypatch.setattr(server, "serve", record)
    return calls


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "dashboard.lan"])
@pytest.mark.parametrize("allow_host", [[], ["--allow-host", "dashboard.lan"]])
def test_binding_beyond_loopback_is_refused_even_with_an_allowed_host(
    host: str,
    allow_host: list[str],
    serve_calls: list[tuple[str, int, Sequence[str]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as refused:
        server.main(["--port", "8760", "--host", host, *allow_host])

    assert refused.value.code == 2
    assert "must bind to loopback" in capsys.readouterr().err
    assert serve_calls == []


def test_loopback_can_serve_additional_host_names(serve_calls: list[tuple[str, int, Sequence[str]]]) -> None:
    args = ["--port", "8760", "--host", "127.0.0.1", "--allow-host", "Dashboard.LAN", "--allow-host", "10.0.0.5"]

    assert server.main(args) == 0
    assert serve_calls == [("127.0.0.1", 8760, ["dashboard.lan", "10.0.0.5"])]


async def test_serve_refuses_non_loopback_before_loading_host_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from forge_dashboard.core.host_config import HostConfigError

    def unexpected_load(_paths: DataPaths) -> None:
        pytest.fail("non-loopback bind reached service setup")

    monkeypatch.setattr(server, "load_host_config", unexpected_load)
    with pytest.raises(HostConfigError, match="must bind to loopback"):
        await server.serve("0.0.0.0", 8760, None, ["dashboard.lan"])


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_needs_no_opt_in(host: str, serve_calls: list[tuple[str, int, Sequence[str]]]) -> None:
    assert server.main(["--port", "8760", "--host", host]) == 0

    assert serve_calls == [(host, 8760, [])]


@pytest.mark.parametrize("name", ["*", "dashboard.lan:8760", "http://dashboard.lan"])
def test_an_allowed_host_must_be_one_plain_name(
    name: str, serve_calls: list[tuple[str, int, Sequence[str]]], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as refused:
        server.main(["--port", "8760", "--allow-host", name])

    assert refused.value.code == 2
    assert "plain host name" in capsys.readouterr().err
    assert serve_calls == []


@pytest.fixture
def paths_without_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DataPaths:
    async def anonymous_auth() -> GitHubAuth:
        return GitHubAuth(AuthSource.NONE, None)

    monkeypatch.setattr(github, "resolve_auth", anonymous_auth)
    paths = DataPaths.default()
    seed_discovery(paths, tmp_path / "no-projects")
    return paths


@pytest.mark.parametrize(
    ("host", "bind_host"), [("localhost", "127.0.0.1"), ("127.0.0.2", "127.0.0.2"), ("::1", "::1")]
)
async def test_serve_passes_numeric_loopback_addresses_to_uvicorn(
    host: str, bind_host: str, paths_without_projects: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    binds: list[str] = []

    class RecordingServer:
        def __init__(self, config: uvicorn.Config) -> None:
            binds.append(config.host)

        async def serve(self) -> None:
            pass

    monkeypatch.setattr(uvicorn, "Server", RecordingServer)
    await server.serve(host, 8760, None)
    assert binds == [bind_host]


async def test_serving_tells_the_cli_only_where_to_reach_it_and_forgets_it_on_exit(
    paths_without_projects: DataPaths,
) -> None:
    paths = paths_without_projects
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    url = f"http://127.0.0.1:{port}"
    serving = asyncio.create_task(server.serve("127.0.0.1", port, None))
    try:
        async with httpx.AsyncClient(base_url=url, timeout=5) as client:
            for _ in range(600):
                try:
                    if (await client.get("/api/health")).is_success:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("the server never became healthy")
            assert json.loads(paths.server_file.read_text(encoding="utf-8")) == {"url": url}
            rebound = await client.get("/api/health", headers={"Host": "evil.example"})
            assert rebound.status_code == 400
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)

    assert not paths.server_file.exists()


def test_invalid_host_config_exits_cleanly_without_removing_existing_server_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forge_dashboard.core.host_config import RESERVED_PORTS_ENV

    paths = DataPaths.default()
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.server_file.write_text(json.dumps({"url": "http://127.0.0.1:8760"}), encoding="utf-8")
    monkeypatch.setenv(RESERVED_PORTS_ENV, "not-a-port")

    with pytest.raises(SystemExit, match=f"^error: {RESERVED_PORTS_ENV}:"):
        server.main(["--port", "8760", "--no-static"])

    assert paths.server_file.is_file()


def test_snapshot_allowed_hosts_keeps_loopback_only_on_loopback_binds() -> None:
    from forge_dashboard.core.host_config import SnapshotHostConfig

    loopback = SnapshotHostConfig(enabled=True, host="127.0.0.1", allowed_hosts=("worker.lan",))
    assert server.snapshot_allowed_hosts(loopback) == {"127.0.0.1", "localhost", "::1", "worker.lan"}

    alt_loopback = SnapshotHostConfig(enabled=True, host="127.0.0.2")
    assert server.snapshot_allowed_hosts(alt_loopback) == {"127.0.0.1", "127.0.0.2", "localhost", "::1"}

    lan = SnapshotHostConfig(enabled=True, host="0.0.0.0", allowed_hosts=("worker.lan", "10.0.0.5"))
    assert server.snapshot_allowed_hosts(lan) == {"worker.lan", "10.0.0.5"}


async def test_preflight_snapshot_config_errors_preserve_existing_server_file(
    paths_without_projects: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge_dashboard.core.host_config import SNAPSHOT_TOKEN_ENV, HostConfigError

    paths = paths_without_projects
    paths.server_file.write_text(json.dumps({"url": "http://127.0.0.1:8760"}), encoding="utf-8")

    # Port conflict with main API fails before touching server.json.
    paths.host_config.write_text("[snapshot]\nenabled = true\nport = 8760\n", encoding="utf-8")
    monkeypatch.setenv(SNAPSHOT_TOKEN_ENV, "ValidDualToken-0123456789abcdef-fedcba9876543210")
    with pytest.raises(HostConfigError, match="must differ from the main API port"):
        await server.serve("127.0.0.1", 8760, None)
    assert paths.server_file.is_file()

    # Missing token fails before touching server.json.
    monkeypatch.delenv(SNAPSHOT_TOKEN_ENV, raising=False)
    paths.host_config.write_text("[snapshot]\nenabled = true\nport = 8762\n", encoding="utf-8")
    with pytest.raises(HostConfigError, match="snapshot listener requires"):
        await server.serve("127.0.0.1", 8760, None)
    assert paths.server_file.is_file()


def _free_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def test_dual_listener_serves_loopback_api_and_authenticated_snapshot_independently(
    paths_without_projects: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import os

    from forge_dashboard.core.host_config import SNAPSHOT_TOKEN_ENV

    paths = paths_without_projects
    token = "DualListenerToken-0123456789abcdef-fedcba9876543210"
    main_port = _free_loopback_port()
    snap_port = _free_loopback_port()
    while snap_port == main_port:
        snap_port = _free_loopback_port()

    paths.host_config.write_text(
        f'[snapshot]\nenabled = true\nhost = "127.0.0.1"\nport = {snap_port}\n', encoding="utf-8"
    )
    monkeypatch.setenv(SNAPSHOT_TOKEN_ENV, token)
    main_url = f"http://127.0.0.1:{main_port}"
    snap_url = f"http://127.0.0.1:{snap_port}"

    serving = asyncio.create_task(server.serve("127.0.0.1", main_port, None))
    try:
        async with (
            httpx.AsyncClient(base_url=main_url, timeout=5) as main_client,
            httpx.AsyncClient(base_url=snap_url, timeout=5) as snap_client,
        ):
            for _ in range(600):
                if serving.done():
                    pytest.fail(f"the dual server exited early: {serving.exception()!r}")
                try:
                    main_ok = (await main_client.get("/api/health")).is_success
                    snap_ready = (await snap_client.get("/api/fleet/snapshot")).status_code == 401
                    if main_ok and snap_ready:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("the dual server never became healthy")

            # Token env var was popped from this process once loaded.
            assert SNAPSHOT_TOKEN_ENV not in os.environ
            # server.json carries only the loopback API URL (no snapshot token or URL).
            assert json.loads(paths.server_file.read_text(encoding="utf-8")) == {"url": main_url}

            # Snapshot listener rejects unauthenticated requests and mutating routes, and serves authenticated GET.
            unauth = await snap_client.get("/api/fleet/snapshot")
            assert unauth.status_code == 401
            authed_post = await snap_client.post(
                "/api/services/gallery/actions/ping",
                json={},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert authed_post.status_code == 403
            authed_get = await snap_client.get(
                "/api/fleet/snapshot",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert authed_get.status_code == 200
            body = authed_get.json()
            assert body["schema_version"] == 1 and body["projects"] == []
            assert token not in authed_get.text

            # Main loopback API and WebSocket stream still work unchanged.
            assert (await main_client.get("/api/services")).status_code == 200
            ws_key = base64.b64encode(b"fedcba9876543210").decode("ascii")
            handshake = "\r\n".join(
                [
                    "GET /api/events HTTP/1.1",
                    f"Host: 127.0.0.1:{main_port}",
                    "Upgrade: websocket",
                    "Connection: Upgrade",
                    f"Sec-WebSocket-Key: {ws_key}",
                    "Sec-WebSocket-Version: 13",
                    "",
                    "",
                ]
            ).encode("ascii")
            reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", main_port), timeout=5)
            try:
                writer.write(handshake)
                await writer.drain()
                reply = await asyncio.wait_for(reader.read(4096), timeout=5)
                assert int(reply.split(b" ", 2)[1]) == 101
            finally:
                writer.close()
                await writer.wait_closed()
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)

    assert not paths.server_file.exists()


async def test_dual_listener_cleans_up_when_either_port_bind_fails(
    paths_without_projects: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge_dashboard.core.host_config import SNAPSHOT_TOKEN_ENV

    paths = paths_without_projects
    token = "BindFailureToken-0123456789abcdef-fedcba9876543210"

    # Case 1: main_port is free, snapshot_port is already bound -> main server tears down cleanly.
    free_main_port = _free_loopback_port()
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_snap_port = int(blocker.getsockname()[1])
        paths.host_config.write_text(
            f'[snapshot]\nenabled = true\nhost = "127.0.0.1"\nport = {occupied_snap_port}\n', encoding="utf-8"
        )
        monkeypatch.setenv(SNAPSHOT_TOKEN_ENV, token)
        with pytest.raises(SystemExit) as failure:
            await asyncio.wait_for(server.serve("127.0.0.1", free_main_port, None), timeout=30)
        assert failure.value.code != 0
    assert not paths.server_file.exists()
    with socket.socket() as verify_free:
        verify_free.bind(("127.0.0.1", free_main_port))

    # Case 2: snapshot_port is free, main_port is already bound -> snapshot server tears down cleanly.
    free_snap_port = _free_loopback_port()
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_main_port = int(blocker.getsockname()[1])
        paths.host_config.write_text(
            f'[snapshot]\nenabled = true\nhost = "127.0.0.1"\nport = {free_snap_port}\n', encoding="utf-8"
        )
        monkeypatch.setenv(SNAPSHOT_TOKEN_ENV, token)
        with pytest.raises(SystemExit) as failure:
            await asyncio.wait_for(server.serve("127.0.0.1", occupied_main_port, None), timeout=30)
        assert failure.value.code != 0
    assert not paths.server_file.exists()
    with socket.socket() as verify_snap_free:
        verify_snap_free.bind(("127.0.0.1", free_snap_port))
