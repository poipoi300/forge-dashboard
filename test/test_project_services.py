"""Manifest services: launch with dependencies and ports, external instances, crashes, and deployments."""

import asyncio
import socket
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable
from pathlib import Path

import httpx
import psutil
import pytest
import respx
from conftest import MANIFEST
from testing_support import wait_for

from forge_dashboard.core.events import EventEnvelope
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.core.service import ActionError, Done, NoInput, ProjectRef
from forge_dashboard.process import ports
from forge_dashboard.services.discovery import DiscoveryService, PathInput
from forge_dashboard.services.jobs import JobIdInput, JobsService, JobStatus
from forge_dashboard.services.manifests import ManifestsService
from forge_dashboard.services.project_services import LogsInput, ProjectServicesService, ServiceRef, env_key
from forge_dashboard.services.projects import ProjectsService

PYTHON = sys.executable.replace(chr(92), "/")
SERVER = """
import http.server
import sys

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path in ("/api/health", "/") else 404)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass

print("serving", flush=True)
http.server.HTTPServer((sys.argv[1], int(sys.argv[2])), Handler).serve_forever()
"""
FRONTEND = """
import os
import time

print("backend is", os.environ["FORGE_SERVICE_URL_BACKEND"], os.environ["FORGE_PROJECT_ID"], flush=True)
time.sleep(600)
"""
LISTENER = """
import socket
import sys
import time

s = socket.socket()
s.bind(("127.0.0.1", int(sys.argv[1])))
s.listen()
print("listening", flush=True)
time.sleep(600)
"""
SERVICES = f"""
[[services]]
id = "backend"
label = "Backend"
argv = ["{PYTHON}", "scripts/server.py", "{{host}}", "{{port}}"]
port = {{ policy = "dynamic" }}
ready = {{ kind = "http", path = "/api/health" }}
open = "/"

[[services]]
id = "frontend"
label = "Frontend"
argv = ["{PYTHON}", "scripts/frontend.py"]
depends_on = ["backend"]
ready = {{ kind = "log", pattern = "backend is http" }}

[[services]]
id = "crashy"
label = "Crashy"
argv = ["{PYTHON}", "-c", "import sys; sys.exit(4)"]

[[deployments]]
id = "prod"
label = "Production"
url = "https://demo.example.com"
machine = "vps-1"
health = {{ path = "/health" }}

[[deployments]]
id = "docs"
label = "Docs"
url = "https://docs.example.com"

[launch]
primary_service = "frontend"
"""


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture
async def services_env(
    data_paths: DataPaths, tmp_path: Path
) -> AsyncIterator[tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime]]:
    runtime = Runtime(data_paths)
    jobs = JobsService(runtime)
    discovery = DiscoveryService(runtime, jobs)
    manifests = ManifestsService(runtime)
    projects = ProjectsService(runtime, discovery, manifests)
    services = ProjectServicesService(runtime, projects, jobs)
    runtime.register([jobs, manifests, projects, services, discovery])
    await runtime.open()
    await runtime.db.kv_put("config", "discovery", {"roots": [str(tmp_path / "none")]})
    await runtime.db.kv_put("config", "services", {"external_scan_s": 600, "deployment_check_s": 3600})
    await runtime.start()
    try:
        yield services, projects, discovery, jobs, runtime
    finally:
        await runtime.stop()


def _project(make_project: Callable[..., Path], extra_manifest: str = SERVICES) -> Path:
    scripts = {"scripts/server.py": SERVER, "scripts/frontend.py": FRONTEND, "scripts/listener.py": LISTENER}
    return make_project("Svc", manifest=MANIFEST + extra_manifest, extra=scripts)


def test_env_keys_follow_the_contract() -> None:
    assert env_key("my-api") == "MY_API"


async def test_launch_starts_dependencies_and_reports_the_address(
    services_env: tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime],
    make_project: Callable[..., Path],
) -> None:
    services, projects, discovery, jobs, _runtime = services_env
    await discovery.add_project(PathInput(path=str(_project(make_project))))
    ref = await services.launch(ProjectRef(project_id="svc"))
    final = await jobs.wait(ref.job_id)
    assert final.status is JobStatus.SUCCEEDED, final.summary
    by_id = {status.service_id: status for status in services.state.services}
    backend = by_id["backend"]
    assert backend.state == "running" and backend.port is not None and backend.owner == "dashboard"
    assert backend.url == f"http://127.0.0.1:{backend.port}/"
    assert by_id["frontend"].state == "running"
    logs = await services.logs(LogsInput(project_id="svc", service_id="frontend"))
    assert f"backend is http://127.0.0.1:{backend.port} svc" in logs.lines
    assert services.url_for("svc", "backend") == f"http://127.0.0.1:{backend.port}"
    briefs = {brief.id: brief for brief in projects.summary("svc").services}
    assert briefs["backend"].address == f"127.0.0.1:{backend.port}" and briefs["crashy"].state == "stopped"
    async with httpx.AsyncClient() as client:
        assert (await client.get(f"http://127.0.0.1:{backend.port}/api/health")).status_code == 200
    detail = await jobs.get(JobIdInput(job_id=ref.job_id))
    assert detail.result == {"url": None, "service_id": "frontend"}
    await services.stop_all(NoInput())
    await wait_for(lambda: all(s.state == "stopped" for s in services.state.services))


async def test_crashes_are_published_for_notifications(
    services_env: tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime],
    make_project: Callable[..., Path],
) -> None:
    services, projects, discovery, _jobs, runtime = services_env
    await discovery.add_project(PathInput(path=str(_project(make_project))))
    async with runtime.bus.subscribe() as events:
        await services.start_service(ServiceRef(project_id="svc", service_id="crashy"))
        received: list[EventEnvelope] = []

        async def crashed() -> None:
            while not any(e.type == "services.crashed" for e in received):
                received.append(await events.get())

        await asyncio.wait_for(crashed(), 20)
    crash = next(e for e in received if e.type == "services.crashed")
    assert crash.notify_kind == "service-crash" and crash.project_id == "svc"
    await services.stop_service(ServiceRef(project_id="svc", service_id="crashy"))
    with pytest.raises(ActionError, match="declares no service"):
        await services.restart_service(ServiceRef(project_id="svc", service_id="ghost"))
    assert projects.summary("svc").health.level.value in ("unknown", "good", "failing")


async def test_instances_running_outside_the_dashboard_show_as_external(
    services_env: tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime],
    make_project: Callable[..., Path],
) -> None:
    services, projects, discovery, jobs, _runtime = services_env
    port = free_port()
    pinned = f"""
[[services]]
id = "api"
label = "API"
argv = ["{PYTHON}", "scripts/listener.py", "{{port}}"]
port = {{ policy = "pinned", port = {port}, evidence = "fixture client config" }}
open = "/"
"""
    project = _project(make_project, pinned)
    await discovery.add_project(PathInput(path=str(project)))
    outside = await asyncio.create_subprocess_exec(
        sys.executable, "scripts/listener.py", str(port), cwd=project, stdout=asyncio.subprocess.PIPE
    )
    try:
        assert outside.stdout is not None
        await outside.stdout.readline()
        await services.scan_external(NoInput())
        [api] = services.state.services
        assert (api.state, api.owner, api.port) == ("external", "external", port)
        launcher = psutil.Process(outside.pid)
        tree = {launcher.pid, *(child.pid for child in launcher.children(recursive=True))}
        assert api.external is not None and api.external.pid in tree
        assert projects.summary("svc").services[0].state == "external"
        launched = await jobs.wait((await services.launch(ProjectRef(project_id="svc"))).job_id)
        assert launched.status is JobStatus.SUCCEEDED and launched.summary == f"http://127.0.0.1:{port}"
    finally:
        outside.kill()
        await outside.wait()


async def test_deployments_are_probed_over_http(
    services_env: tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime],
    make_project: Callable[..., Path],
) -> None:
    services, projects, discovery, _jobs, _runtime = services_env
    await discovery.add_project(PathInput(path=str(_project(make_project))))
    with respx.mock(assert_all_called=False) as router:
        router.get("https://demo.example.com/health").mock(return_value=httpx.Response(503))
        state = await services.check_deployments(NoInput())
    by_id = {d.deployment_id: d for d in state.deployments}
    assert (by_id["prod"].health, by_id["prod"].status_code, by_id["prod"].machine) == ("down", 503, "vps-1")
    assert by_id["docs"].health == "unchecked"
    with respx.mock(assert_all_called=False) as router:
        router.get("https://demo.example.com/health").mock(return_value=httpx.Response(200))
        await services.check_deployments(NoInput())
    briefs = {d.id: d for d in projects.summary("svc").deployments}
    assert briefs["prod"].health == "up"
    with respx.mock(assert_all_called=False) as router:
        router.get("https://demo.example.com/health").mock(side_effect=httpx.ConnectError("unreachable"))
        state = await services.check_deployments(NoInput())
    assert next(d for d in state.deployments if d.deployment_id == "prod").error == "unreachable"


async def test_deployments_do_not_follow_redirects_unless_explicitly_configured(
    services_env: tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime],
    make_project: Callable[..., Path],
) -> None:
    services, projects, discovery, _jobs, _runtime = services_env
    extra = """
[[deployments]]
id = "sso"
label = "SSO Protected"
url = "https://sso-protected.example.com"
health = { path = "/health" }

[[deployments]]
id = "opt-in"
label = "Opt-In Redirect"
url = "https://opt-in.example.com"
health = { path = "/health", follow_redirects = true }

[[deployments]]
id = "expect-302"
label = "Expect 302"
url = "https://expect302.example.com"
health = { path = "/health", expect_status = 302 }

[[deployments]]
id = "loop"
label = "Redirect Loop"
url = "https://loop.example.com"
health = { path = "/health", follow_redirects = true }

[[deployments]]
id = "bad-loc"
label = "Bad Location"
url = "https://badloc.example.com"
health = { path = "/health", follow_redirects = true }

[[deployments]]
id = "bad-scheme"
label = "Bad Scheme Redirect"
url = "https://badscheme.example.com"
health = { path = "/health", follow_redirects = true }
"""
    root = _project(make_project, extra)
    await discovery.add_project(PathInput(path=str(root)))

    # Pre-probe visibility: manifest deployments appear immediately as unchecked before the first poll.
    initial = {d.deployment_id: d for d in services.state.deployments}
    assert set(initial) == {"sso", "opt-in", "expect-302", "loop", "bad-loc", "bad-scheme"}
    assert all(d.health == "unchecked" for d in initial.values())

    with respx.mock(assert_all_called=False) as router:
        router.get("https://sso-protected.example.com/health").mock(
            return_value=httpx.Response(302, headers={"Location": "https://auth.example.com/login"})
        )
        router.get("https://auth.example.com/login").mock(return_value=httpx.Response(200, text="login"))
        router.get("https://opt-in.example.com/health").mock(
            return_value=httpx.Response(302, headers={"Location": "https://opt-in.example.com/ok"})
        )
        router.get("https://opt-in.example.com/ok").mock(return_value=httpx.Response(200, text="ok"))
        router.get("https://expect302.example.com/health").mock(
            return_value=httpx.Response(302, headers={"Location": "https://expect302.example.com/next"})
        )
        router.get("https://loop.example.com/health").mock(
            return_value=httpx.Response(302, headers={"Location": "https://loop.example.com/health"})
        )
        router.get("https://badloc.example.com/health").mock(
            return_value=httpx.Response(
                302, headers={"Location": "http://user:secretpw@badloc.example.com:notaport/x?token=abc"}
            )
        )
        router.get("https://badscheme.example.com/health").mock(
            return_value=httpx.Response(302, headers={"Location": "javascript:alert(1)"})
        )
        state = await services.check_deployments(NoInput())

    by_id = {d.deployment_id: d for d in state.deployments}
    assert (by_id["sso"].health, by_id["sso"].status_code) == ("down", 302)
    assert (by_id["opt-in"].health, by_id["opt-in"].status_code) == ("up", 200)
    assert (by_id["expect-302"].health, by_id["expect-302"].status_code) == ("up", 302)
    assert by_id["loop"].health == "down" and by_id["loop"].error is not None
    assert by_id["bad-loc"].health == "down" and by_id["bad-loc"].error is not None
    assert "secretpw" not in by_id["bad-loc"].error and "token=abc" not in by_id["bad-loc"].error
    assert by_id["bad-scheme"].health == "down" and by_id["bad-scheme"].error is not None

    briefs = {d.id: d for d in projects.summary("svc").deployments}
    assert briefs["sso"].health == "down" and briefs["opt-in"].health == "up"

    # Changing health config (e.g. toggling follow_redirects) invalidates cached probe status immediately.
    manifest_file = root / "forge.project.toml"
    manifest_file.write_text(
        manifest_file.read_text(encoding="utf-8").replace(
            'health = { path = "/health", follow_redirects = true }',
            'health = { path = "/health", follow_redirects = false }',
            1,
        ),
        encoding="utf-8",
    )
    await projects.refresh("svc")
    reloaded = {d.deployment_id: d for d in services.state.deployments}
    assert reloaded["opt-in"].health == "unchecked"

    # Removing the project prunes its deployments immediately.
    await services.project_removed("svc")
    assert all(d.project_id != "svc" for d in services.state.deployments)


# --- the supervisor follows the manifest ---

ServicesEnv = tuple[ProjectServicesService, ProjectsService, DiscoveryService, JobsService, Runtime]


def _worker(service_id: str, generation: str) -> str:
    """A portless service that prints its generation, so a log shows which manifest it was started from."""
    script = f"print('generation {generation}', flush=True); import time; time.sleep(600)"
    return f"""
[[services]]
id = "{service_id}"
label = "{service_id.title()}"
argv = ["{PYTHON}", "-c", "{script}"]
"""


def _manifest_text(*extra: str) -> str:
    base: str = MANIFEST
    return base.replace("{name}", "Svc").replace("{project_id}", "svc") + "".join(extra)


def _lines_now(services: ProjectServicesService, service_id: str) -> list[str]:
    return services._supervisors["svc"].log_lines(service_id)


def _state_of(services: ProjectServicesService, service_id: str) -> str:
    return next(status.state for status in services.state.services if status.service_id == service_id)


async def _log_lines(services: ProjectServicesService, service_id: str) -> list[str]:
    return (await services.logs(LogsInput(project_id="svc", service_id=service_id))).lines


async def test_restart_runs_the_argv_the_manifest_has_now(
    services_env: ServicesEnv, make_project: Callable[..., Path]
) -> None:
    services, projects, discovery, _jobs, _runtime = services_env
    root = make_project("Svc", manifest=MANIFEST + _worker("worker", "one"))
    await discovery.add_project(PathInput(path=str(root)))
    worker = ServiceRef(project_id="svc", service_id="worker")
    await services.start_service(worker)
    await wait_for(lambda: _state_of(services, "worker") == "running")

    manifest = root / "forge.project.toml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("generation one", "generation two"), "utf-8")
    await projects.refresh("svc")
    assert _state_of(services, "worker") == "running"  # a running service is left alone

    await services.restart_service(worker)
    await wait_for(lambda: _state_of(services, "worker") == "running")
    await wait_for(lambda: "generation two" in _lines_now(services, "worker"))
    assert "generation one" not in _lines_now(services, "worker")
    await services.stop_service(worker)


async def test_a_service_dropped_from_the_manifest_leaves_the_supervisor_once_it_stops(
    services_env: ServicesEnv, make_project: Callable[..., Path]
) -> None:
    services, projects, discovery, _jobs, _runtime = services_env
    root = make_project("Svc", manifest=MANIFEST + _worker("worker", "one") + _worker("keeper", "one"))
    await discovery.add_project(PathInput(path=str(root)))
    worker = ServiceRef(project_id="svc", service_id="worker")
    await services.start_service(worker)
    await wait_for(lambda: _state_of(services, "worker") == "running")

    (root / "forge.project.toml").write_text(_manifest_text(_worker("keeper", "one")), "utf-8")
    await projects.refresh("svc")
    assert await _log_lines(services, "worker")  # still supervised while it runs

    await services.stop_service(worker)
    with pytest.raises(ActionError, match="declares no service"):
        await services.logs(LogsInput(project_id="svc", service_id="worker"))
    assert await _log_lines(services, "keeper") == []


async def test_a_service_dropped_from_the_manifest_while_stopped_leaves_at_once(
    services_env: ServicesEnv, make_project: Callable[..., Path]
) -> None:
    services, projects, discovery, _jobs, _runtime = services_env
    root = make_project("Svc", manifest=MANIFEST + _worker("worker", "one") + _worker("keeper", "one"))
    await discovery.add_project(PathInput(path=str(root)))
    (root / "forge.project.toml").write_text(_manifest_text(_worker("keeper", "one")), "utf-8")
    await projects.refresh("svc")
    with pytest.raises(ActionError, match="declares no service"):
        await services.start_service(ServiceRef(project_id="svc", service_id="worker"))


# --- a port holder the dashboard did not start is never killed without confirmation ---


async def test_start_and_restart_leave_a_listener_the_dashboard_did_not_start_and_block_for_confirmation(
    services_env: ServicesEnv, make_project: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    services, _projects, discovery, _jobs, _runtime = services_env
    port = free_port()
    pinned = f"""
[[services]]
id = "api"
label = "API"
argv = ["{PYTHON}", "scripts/listener.py", "{{port}}"]
port = {{ policy = "pinned", port = {port}, evidence = "fixture client config" }}
"""
    project = _project(make_project, pinned)
    await discovery.add_project(PathInput(path=str(project)))
    api = ServiceRef(project_id="svc", service_id="api")
    outside = await asyncio.create_subprocess_exec(
        sys.executable, "scripts/listener.py", str(port), cwd=project, stdout=asyncio.subprocess.PIPE
    )
    try:
        assert outside.stdout is not None
        await outside.stdout.readline()
        await services.scan_external(NoInput())  # the dashboard knows it as an external instance of the service

        def held_lines() -> int:
            return sum("is held by" in line for line in _lines_now(services, "api"))

        async def blocked_again(action: Callable[[ServiceRef], Awaitable[Done]], times: int) -> None:
            await action(api)
            await wait_for(lambda: held_lines() == times)
            assert outside.returncode is None

        await blocked_again(services.start_service, 1)
        await blocked_again(services.restart_service, 2)
        await wait_for(lambda: _state_of(services, "api") == "blocked")
        [blocked] = services.state.services
        assert blocked.blocked_by is not None and blocked.external is not None

        def refuse(holder: ports.PortHolder, timeout_s: float = 3.0) -> bool:
            raise PermissionError(f"cannot verify process {holder.pid} (?): access denied")

        with monkeypatch.context() as patch:
            patch.setattr(ports, "reclaim", refuse)
            with pytest.raises(ActionError, match="cannot verify process") as refused:
                await services.release_port(api)
        assert refused.value.status == 409 and outside.returncode is None

        await services.release_port(api)
        await wait_for(lambda: _state_of(services, "api") == "running")
        await asyncio.wait_for(outside.wait(), 10)
        await services.stop_service(api)
    finally:
        if outside.returncode is None:
            outside.kill()
        await outside.wait()


# --- state publishing and stopping ---


def test_a_change_reported_without_a_running_loop_fails_loudly_and_does_not_wedge_publishing(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(data_paths)
    jobs = JobsService(runtime)
    projects = ProjectsService(runtime, DiscoveryService(runtime, jobs), ManifestsService(runtime))
    services = ProjectServicesService(runtime, projects, jobs)
    published: list[int] = []
    monkeypatch.setattr(services, "_publish", lambda: published.append(1))

    with pytest.raises(RuntimeError, match="no running event loop"):
        services._changed()

    async def inside_a_loop() -> None:
        services._changed()
        services._changed()  # coalesced into the same publish
        await asyncio.sleep(0)

    asyncio.run(inside_a_loop())
    assert published == [1]


async def test_stop_all_names_the_services_that_would_not_stop(
    services_env: ServicesEnv, make_project: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    services, _projects, discovery, _jobs, _runtime = services_env
    await discovery.add_project(PathInput(path=str(_project(make_project))))

    async def stuck(timeout_s: float = 20.0) -> list[str]:
        return ["backend"]

    monkeypatch.setattr(services._supervisors["svc"], "stop_all", stuck)
    with pytest.raises(ActionError, match="could not stop: svc/backend") as failure:
        await services.stop_all(NoInput())
    assert failure.value.status == 500


# --- host-local reserved ports (offline, no real network sockets) ---


class _FakeProcessHandle:
    pid = 54321

    def __init__(self) -> None:
        self._stopped = asyncio.Event()

    def is_alive(self) -> bool:
        return not self._stopped.is_set()

    def tree_pids(self) -> set[int]:
        return {self.pid}

    async def lines(self) -> AsyncIterator[str]:
        await self._stopped.wait()
        if False:
            yield ""

    async def wait(self) -> int:
        await self._stopped.wait()
        return 0

    async def stop(self, grace_s: float = 0.0, on_stage: Callable[[str], None] | None = None) -> None:
        self._stopped.set()


def _offline_ports(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fallback_port: int = 43210,
    holders_by_port: dict[int, list[ports.PortHolder]] | None = None,
) -> list[tuple[int | None, frozenset[int]]]:
    """Stub port allocation, listener inspection, and process spawning without opening sockets."""
    from forge_dashboard.process import tree
    from forge_dashboard.supervisor import core as supervisor_core

    allocated: list[tuple[int | None, frozenset[int]]] = []
    holders_map = holders_by_port or {}

    def fake_allocate(preferred: int | None, reserved: Collection[int] = ()) -> int:
        res = frozenset(reserved)
        allocated.append((preferred, res))
        if preferred is not None and preferred not in res:
            return preferred
        return fallback_port

    def fake_holders(checked: Iterable[int]) -> list[ports.PortHolder]:
        found: list[ports.PortHolder] = []
        for port in checked:
            found.extend(holders_map.get(port, []))
        return found

    async def fake_spawn(_argv: tuple[str, ...], _cwd: Path, _env: object = None) -> _FakeProcessHandle:
        return _FakeProcessHandle()

    monkeypatch.setattr(ports, "allocate_port", fake_allocate)
    monkeypatch.setattr(ports, "holders", fake_holders)
    monkeypatch.setattr(ports, "port_has_listener", lambda port: bool(holders_map.get(port)))
    monkeypatch.setattr(ports, "still_running", lambda identities: dict(identities))
    monkeypatch.setattr(ports, "create_times", lambda _pids: {})
    monkeypatch.setattr(tree, "spawn", fake_spawn)
    monkeypatch.setattr(supervisor_core, "READINESS_POLL_S", 0.01)
    return allocated


async def _start_offline_services_env(
    data_paths: DataPaths, tmp_path: Path, *, reserved_ports: list[int] | None = None
) -> tuple[ProjectServicesService, DiscoveryService, Runtime]:
    from forge_dashboard.core.host_config import HostConfig

    host_config = HostConfig(reserved_ports=tuple(reserved_ports)) if reserved_ports is not None else None
    runtime = Runtime(data_paths, host_config=host_config)
    jobs = JobsService(runtime)
    discovery = DiscoveryService(runtime, jobs)
    manifests = ManifestsService(runtime)
    projects = ProjectsService(runtime, discovery, manifests)
    services = ProjectServicesService(runtime, projects, jobs)
    runtime.register([jobs, manifests, projects, services, discovery])
    await runtime.open()
    await runtime.db.kv_put("config", "discovery", {"roots": [str(tmp_path / "none")]})
    await runtime.db.kv_put("config", "services", {"external_scan_s": 600, "deployment_check_s": 3600})
    await runtime.start()
    return services, discovery, runtime


async def test_project_services_respects_host_config_reserved_ports_and_allows_unreserved_8000(
    data_paths: DataPaths,
    tmp_path: Path,
    make_project: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forge_dashboard.core.host_config import RESERVED_PORTS_ENV

    manifest = f"""
[[services]]
id = "pref-reserved"
label = "Pref Reserved"
argv = ["{PYTHON}", "-c", "pass"]
port = {{ policy = "dynamic", preferred = 9100 }}
ready = {{ kind = "none" }}

[[services]]
id = "pref-8000"
label = "Pref 8000"
argv = ["{PYTHON}", "-c", "pass"]
port = {{ policy = "dynamic", preferred = 8000 }}
ready = {{ kind = "none" }}
"""
    root = make_project("Svc", manifest=MANIFEST + manifest)

    # 1. Default config reserves (8000, 8317): 8000 is skipped, 9100 is allowed.
    allocated = _offline_ports(monkeypatch, fallback_port=41001)
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path)
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await services.start_service(ServiceRef(project_id="svc", service_id="pref-8000"))
        await wait_for(lambda: _state_of(services, "pref-8000") == "running")
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pref-8000"].port == 41001
        assert allocated == [(8000, frozenset({8000, 8317}))]
    finally:
        await runtime.stop()

    # 2. host.toml overrides reserved ports to [9100]: 9100 is skipped, 8000 is allowed.
    data_paths.host_config.write_text("reserved_ports = [9100]\n", encoding="utf-8")
    allocated = _offline_ports(monkeypatch, fallback_port=41002)
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path)
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await services.start_service(ServiceRef(project_id="svc", service_id="pref-reserved"))
        await services.start_service(ServiceRef(project_id="svc", service_id="pref-8000"))
        await wait_for(
            lambda: _state_of(services, "pref-reserved") == "running" and _state_of(services, "pref-8000") == "running"
        )
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pref-reserved"].port == 41002
        assert by_id["pref-8000"].port == 8000
    finally:
        await runtime.stop()

    # 3. Env var overrides host.toml (empty clears all reserved ports).
    monkeypatch.setenv(RESERVED_PORTS_ENV, "")
    allocated = _offline_ports(monkeypatch, fallback_port=41003)
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path)
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await services.start_service(ServiceRef(project_id="svc", service_id="pref-reserved"))
        await wait_for(lambda: _state_of(services, "pref-reserved") == "running")
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pref-reserved"].port == 9100
        assert allocated == [(9100, frozenset())]
    finally:
        await runtime.stop()

    # 4. Explicit Runtime host_config injection overrides host.toml and env.
    allocated = _offline_ports(monkeypatch, fallback_port=41004)
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path, reserved_ports=[9100])
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await services.start_service(ServiceRef(project_id="svc", service_id="pref-reserved"))
        await wait_for(lambda: _state_of(services, "pref-reserved") == "running")
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pref-reserved"].port == 41004
    finally:
        await runtime.stop()

    # 5. Stopping and restarting the same Runtime reloads host.toml into existing supervisors.
    monkeypatch.delenv(RESERVED_PORTS_ENV, raising=False)
    data_paths.host_config.write_text("reserved_ports = [9100]\n", encoding="utf-8")
    allocated = _offline_ports(monkeypatch, fallback_port=41005)
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path)
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await runtime.stop()
        data_paths.host_config.write_text("reserved_ports = []\n", encoding="utf-8")
        await runtime.start()
        await services.start_service(ServiceRef(project_id="svc", service_id="pref-reserved"))
        await wait_for(lambda: _state_of(services, "pref-reserved") == "running")
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pref-reserved"].port == 9100
        assert allocated == [(9100, frozenset())]
    finally:
        await runtime.stop()


async def test_pinned_services_check_live_holders_independently_of_reserved_ports(
    data_paths: DataPaths,
    tmp_path: Path,
    make_project: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = f"""
[[services]]
id = "pinned-reserved"
label = "Pinned Reserved"
argv = ["{PYTHON}", "-c", "pass"]
port = {{ policy = "pinned", port = 9100, evidence = "fixture client" }}
ready = {{ kind = "none" }}

[[services]]
id = "pinned-unreserved"
label = "Pinned Unreserved"
argv = ["{PYTHON}", "-c", "pass"]
port = {{ policy = "pinned", port = 8000, evidence = "fixture client" }}
ready = {{ kind = "none" }}
"""
    root = make_project("Svc", manifest=MANIFEST + manifest)
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text("reserved_ports = [9100]\n", encoding="utf-8")

    # Pinned port 9100 is in reserved_ports, but has no live holder -> starts on 9100.
    # Pinned port 8000 is NOT in reserved_ports, but has a foreign live holder -> blocked.
    foreign = ports.PortHolder(port=8000, pid=9999, name="foreign-app", cmdline=(), cwd=None, create_time=10.0)
    _offline_ports(monkeypatch, holders_by_port={8000: [foreign]})
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path)
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await services.start_service(ServiceRef(project_id="svc", service_id="pinned-reserved"))
        await services.start_service(ServiceRef(project_id="svc", service_id="pinned-unreserved"))
        await wait_for(
            lambda: (
                _state_of(services, "pinned-reserved") == "running"
                and _state_of(services, "pinned-unreserved") == "blocked"
            )
        )
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pinned-reserved"].port == 9100
        assert by_id["pinned-unreserved"].blocked_by == "foreign-app (pid 9999)"
    finally:
        await runtime.stop()

    # Pinned port 9100 IS in reserved_ports AND has a foreign live holder -> blocked by live holder.
    foreign_reserved = ports.PortHolder(port=9100, pid=8888, name="other-app", cmdline=(), cwd=None, create_time=20.0)
    _offline_ports(monkeypatch, holders_by_port={9100: [foreign_reserved]})
    services, discovery, runtime = await _start_offline_services_env(data_paths, tmp_path)
    try:
        await discovery.add_project(PathInput(path=str(root)))
        await services.start_service(ServiceRef(project_id="svc", service_id="pinned-reserved"))
        await wait_for(lambda: _state_of(services, "pinned-reserved") == "blocked")
        by_id = {s.service_id: s for s in services.state.services}
        assert by_id["pinned-reserved"].blocked_by == "other-app (pid 8888)"
    finally:
        await runtime.stop()


async def test_runtime_open_fails_on_invalid_host_config_before_opening_database(data_paths: DataPaths) -> None:
    from forge_dashboard.core.host_config import HostConfigError

    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text("reserved_ports = [0]\n", encoding="utf-8")
    runtime = Runtime(data_paths)
    with pytest.raises(HostConfigError, match=r"host\.toml"):
        await runtime.open()
    assert not data_paths.database.exists()
