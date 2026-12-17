"""Authenticated read-only remote fleet inventory snapshot: domain projection, auth, and negative routing."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
import uvicorn
from conftest import MANIFEST, Git
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from testing_support import wait_for

from forge_dashboard.api.snapshot import (
    MAX_SNAPSHOT_TOKEN_LENGTH,
    MIN_SNAPSHOT_TOKEN_LENGTH,
    SecretToken,
    create_snapshot_app,
    validate_snapshot_token,
)
from forge_dashboard.container import build_runtime
from forge_dashboard.core.paths import DataPaths
from forge_dashboard.core.runtime import Runtime
from forge_dashboard.core.service import NoInput, ProjectRef
from forge_dashboard.domain.fleet_snapshot import (
    SNAPSHOT_SCHEMA_VERSION,
    build_fleet_snapshot,
    canonical_git_origin,
    sanitize_snapshot_text,
    sanitize_snapshot_url,
)
from forge_dashboard.domain.summary import (
    CheckFacts,
    CiFacts,
    GitFacts,
    Health,
    HealthLevel,
    HealthReason,
    Lifecycle,
    ProjectSummary,
    StandardsFacts,
)
from forge_dashboard.services.checks import ChecksService, RunChecksInput
from forge_dashboard.services.discovery import DiscoveryService, PathInput
from forge_dashboard.services.git import GitService
from forge_dashboard.services.github import GitHubService
from forge_dashboard.services.jobs import JobsService, JobStatus
from forge_dashboard.services.project_services import DeploymentStatus, ProjectServicesService, ProjectServiceStatus
from forge_dashboard.services.projects import ProjectSettings, ProjectsService, SettingsInput

SYNTH_TOKEN = "SynthFleetToken-9f3a7c2e-4b8d-41a6-a5f0-0123456789ab"
AUTH_HEADERS = {"Authorization": f"Bearer {SYNTH_TOKEN}"}
SNAPSHOT_URL = "http://127.0.0.1:8762"
PYTHON = sys.executable.replace(chr(92), "/")


# --- canonical Git origin & sanitization ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://github.com/Poipoi300/Forge-Dashboard.git", "github.com/poipoi300/forge-dashboard"),
        ("https://user:ghp_secret123@github.com/Poipoi300/Forge-Dashboard.git", "github.com/poipoi300/forge-dashboard"),
        ("https://token@github.com/poipoi300/forge-dashboard?token=abc#frag", "github.com/poipoi300/forge-dashboard"),
        ("git@github.com:Poipoi300/Forge-Dashboard.git", "github.com/poipoi300/forge-dashboard"),
        ("ssh://git@ssh.github.com:443/Poipoi300/Forge-Dashboard.git", "github.com/poipoi300/forge-dashboard"),
        ("https://github.com/poipoi300/forge-dashboard.git/", "github.com/poipoi300/forge-dashboard"),
        ("git@git.lan:Team/App.git", "git.lan/Team/App"),
        ("git@git.lan:/Team/App.git", "git.lan/Team/App"),
        ("https://tok@git.lan/Team/App.git", "git.lan/Team/App"),
        ("user:p@ss@git.lan:Team/App.git", "git.lan/Team/App"),
        ("ssh://git@git.lan:2222/Team/App.git", "git.lan:2222/Team/App"),
        ("ssh://git@git.lan:22/Team/App.git", "git.lan/Team/App"),
        ("http://git.lan:80/Team/App", "git.lan/Team/App"),
        ("git://git.lan:9418/Team/App.git", "git.lan/Team/App"),
        ("https://[2001:db8::1]:8443/org/repo.git", "[2001:db8::1]:8443/org/repo"),
        ("https://[2001:db8::1]/org/repo.git", "[2001:db8::1]/org/repo"),
    ],
)
def test_canonical_git_origin_normalizes_and_strips_credentials(raw: str, expected: str) -> None:
    assert canonical_git_origin(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "/tmp/bare/repo.git",
        "file:///tmp/bare/repo.git",
        "./relative/repo",
        "../parent/repo",
        "~/repo.git",
        "C:/Users/alice/repo",
        "C:\\Users\\alice\\repo",
        "https://github.com/",
        "https://github.com/.git",
        "https://github.com/org/../secret",
        "https://github.com/org//repo",
        "https://bad host/org/repo",
        "https://github.com/org/repo\n",
        "ftp://git.lan/org/repo",
        "not-a-remote",
        "https://example.com/" + ("a" * 600),
        "user:sec/ret@git.lan:Team/App.git",
        "user:mysecret?foo@github.com:org/repo.git",
        "user:mysecret#foo@github.com:org/repo.git",
        "https://user:p@ss/word@github.com/org/repo.git",
        "https://token-part1/secret-part2?x@github.com/org/repo.git",
        "https://user:1234/mysecret#frag@github.com/org/repo.git",
    ],
)
def test_canonical_git_origin_rejects_local_paths_and_malformed_remotes(raw: str | None) -> None:
    assert canonical_git_origin(raw) is None


def test_sanitize_snapshot_url_and_text_strip_secrets_and_bound_length() -> None:
    assert (
        sanitize_snapshot_url("https://user:secret@demo.example.com:8443/app?token=abc#sec")
        == "https://demo.example.com:8443/app"
    )
    assert sanitize_snapshot_url("http://[::1]:8080/health?k=1") == "http://[::1]:8080/health"
    assert sanitize_snapshot_url("ftp://demo.example.com/a") is None
    assert sanitize_snapshot_url("https://demo.example.com/a b") is None
    assert sanitize_snapshot_url(None) is None

    error_text = (
        "ConnectError for https://admin:topsecret@sso.lan/login?code=xyz123; "
        "Authorization: Bearer supersecretvalue12345"
    )
    sanitized = sanitize_snapshot_text(error_text, max_chars=256)
    assert "topsecret" not in sanitized
    assert "code=xyz123" not in sanitized
    assert "supersecretvalue12345" not in sanitized
    assert "https://sso.lan/login" in sanitized

    # Embedded IPv6 URLs, zone IDs, bracketed query keys, and malformed `@`-in-query URLs must be redacted too.
    ipv6_error = (
        "Failed https://SuperSecretToken@[::1]:8443/login?code=OAuthSecret999 and "
        "ssh://user:topsecret@[::1]/repo and https://[::1]:8080/health?sig=AbcDef123"
    )
    sanitized_ipv6 = sanitize_snapshot_text(ipv6_error, max_chars=256)
    for leaked in ("SuperSecretToken", "OAuthSecret999", "topsecret", "AbcDef123"):
        assert leaked not in sanitized_ipv6
    assert "https://[::1]:8443/login" in sanitized_ipv6
    assert "https://[::1]:8080/health" in sanitized_ipv6

    bracketed_query = sanitize_snapshot_text(
        "probe failed for https://example.com/api?filter[x]=1&code=LEAKED_CODE_456"
    )
    assert "LEAKED_CODE_456" not in bracketed_query and bracketed_query == "probe failed for https://example.com/api"

    zone_id = sanitize_snapshot_text(
        "probe failed for https://user:pass@[fe80::1%25eth0]:8443/path?code=LEAKED_CODE_123"
    )
    assert "pass" not in zone_id and "LEAKED_CODE_123" not in zone_id
    assert "https://[fe80::1%25eth0]:8443/path" in zone_id

    prose_brackets = sanitize_snapshot_text("[https://example.com/api?ids[]=1&code=SECRET_789]")
    assert prose_brackets == "[https://example.com/api]"

    prose_parens = sanitize_snapshot_text("(https://example.com/api?filter=(a)&code=SECRET_PARENS)")
    assert prose_parens == "(https://example.com/api)"

    for tricky in (
        "probe failed for https://example.com/api?ids[]=1&code=LEAKED_CODE_ARRAY",
        "probe failed for https://example.com/api?filter[a][]=1&code=LEAKED_CODE_ARRAY2",
        "probe failed for https://example.com/api?a[b[c]]=1&code=LEAKED_CODE_NESTED",
        "probe failed for https://example.com/api?filter=(a)&code=LEAKED_CODE_PARENS",
        "probe failed for https://SuperSecretToken@[::1/path?code=LEAKED_BAD_V6",
    ):
        scrubbed = sanitize_snapshot_text(tricky)
        assert "LEAKED_" not in scrubbed and "SuperSecretToken" not in scrubbed

    malformed_cred = sanitize_snapshot_text("probe failed for https://user:1234/mysecret?foo@github.com/org/repo")
    assert "mysecret" not in malformed_cred and "1234" not in malformed_cred
    assert sanitize_snapshot_url("https://user:1234/mysecret?foo@github.com/org/repo") is None

    # Oversized github_repo fallback must not bypass snapshot bounds.
    huge_repo = "org/" + ("r" * 600)
    oversized = build_fleet_snapshot(
        [_summary("huge", git=GitFacts(origin_url=f"https://github.com/{huge_repo}", github_repo=huge_repo))],
        machine="box",
        loaded=True,
    )
    assert oversized.projects[0].git is not None
    assert oversized.projects[0].git.canonical_origin is None
    assert oversized.projects[0].git.github_repo is None

    clamped = sanitize_snapshot_text("x" * 400, max_chars=40)
    assert len(clamped) == 40 and clamped.endswith("...")


# --- pure projection & bounding ---


def _summary(project_id: str, **overrides: Any) -> ProjectSummary:
    base: dict[str, Any] = {
        "id": project_id,
        "name": project_id.title(),
        "role": "managed",
        "path": f"/home/private/secret-workspace/{project_id}",
        "machine": "worker-synth",
        "status_note": "private maintainer note",
    }
    return ProjectSummary.model_validate({**base, **overrides})


def test_projection_omits_stale_ports_private_paths_and_orphans_and_preserves_hidden_projects() -> None:
    summaries = [
        _summary(
            "zeta",
            health=Health(
                level=HealthLevel.FAILING,
                reasons=[
                    HealthReason(
                        source="checks",
                        level=HealthLevel.FAILING,
                        message="failed fetching https://u:pw@host.lan/p?tok=1",
                    )
                ],
            ),
            git=GitFacts(
                branch="feat/x",
                head_sha="abcdef0123456789abcdef0123456789abcdef01",
                origin_url="https://user:secret_pass@github.com/Org/Zeta.git",
                github_repo="Org/Zeta",
                dirty=2,
                ahead=1,
                behind=0,
                unpushed=1,
            ),
            checks=CheckFacts(result="failing", passed=1, failed=1, total=2, stale=True, sha="abcdef0"),
            ci=CiFacts(conclusion="failure", workflows=1),
            standards=StandardsFacts(passing=7, total=8, drift=True),
        ),
        _summary("alpha", status=Lifecycle.PAUSED),
    ]
    services = [
        ProjectServiceStatus(
            project_id="zeta",
            service_id="api",
            label="API",
            state="running",
            host="127.0.0.1",
            port=41234,
            url="http://127.0.0.1:41234/?token=secret",
            started_at=100.0,
            restarts=1,
            machine="worker-synth",
            owner="dashboard",
        ),
        # Stopped service carrying a stale previous port from SupervisedService.endpoint: must project as None.
        ProjectServiceStatus(
            project_id="zeta",
            service_id="stale-worker",
            label="Stale Worker",
            state="stopped",
            host="127.0.0.1",
            port=41235,
            url="http://127.0.0.1:41235/",
            started_at=50.0,
            restarts=2,
            machine="worker-synth",
            owner="none",
        ),
        ProjectServiceStatus(
            project_id="alpha",
            service_id="ext",
            label="External",
            state="external",
            host="127.0.0.1",
            port=42000,
            url="http://127.0.0.1:42000/",
            machine="worker-synth",
            owner="external",
        ),
        ProjectServiceStatus(
            project_id="orphan",
            service_id="ghost",
            label="Ghost",
            state="running",
            host="127.0.0.1",
            port=49999,
            machine="worker-synth",
            owner="dashboard",
        ),
    ]
    deployments = [
        DeploymentStatus(
            project_id="zeta",
            deployment_id="prod",
            label="Prod",
            url="https://user:pw@demo.example.com/app?key=1",
            machine="vps-1",
            environment="production",
            health="down",
            status_code=302,
            checked_at=200.0,
            error="redirected to https://u:pw@sso.example.com/auth?next=/",
        ),
        DeploymentStatus(
            project_id="orphan",
            deployment_id="ghost",
            label="Ghost",
            url="https://ghost.example.com",
            environment="production",
            health="down",
        ),
    ]

    snapshot = build_fleet_snapshot(
        summaries,
        hidden_ids={"alpha"},
        services=services,
        deployments=deployments,
        machine="worker-synth",
        loaded=True,
        generated_at=1700000000.0,
    )

    assert snapshot.schema_version == SNAPSHOT_SCHEMA_VERSION
    assert snapshot.truncated is False
    assert [project.id for project in snapshot.projects] == ["alpha", "zeta"]
    assert snapshot.totals.model_dump() == {
        "projects": 2,
        "failing": 1,
        "running_services": 2,
        "deployments_down": 1,
    }

    alpha, zeta = snapshot.projects
    assert alpha.hidden is True and alpha.services[0].port == 42000 and alpha.services[0].owner == "external"
    assert zeta.hidden is False
    assert zeta.git is not None
    assert zeta.git.canonical_origin == "github.com/org/zeta"
    assert zeta.git.github_repo == "org/zeta"
    assert zeta.git.branch == "feat/x"
    assert zeta.git.head_sha == "abcdef0123456789abcdef0123456789abcdef01"
    assert zeta.gates.checks_result == "failing" and zeta.gates.checks_stale is True
    assert zeta.gates.ci_conclusion == "failure" and zeta.gates.standards_drift is True

    svc_by_id = {svc.id: svc for svc in zeta.services}
    assert svc_by_id["api"].port == 41234 and svc_by_id["api"].url == "http://127.0.0.1:41234/"
    assert svc_by_id["stale-worker"].port is None and svc_by_id["stale-worker"].url is None
    assert svc_by_id["stale-worker"].started_at is None

    dep = zeta.deployments[0]
    assert dep.url == "https://demo.example.com/app"
    assert dep.health == "down" and dep.status_code == 302
    assert dep.error is not None and "pw" not in dep.error and "next=" not in dep.error

    wire = snapshot.model_dump_json()
    for forbidden in ("secret-workspace", "private maintainer note", "secret_pass", "token=secret", "orphan", "pw@"):
        assert forbidden not in wire


def test_projection_collection_truncation_preserves_pre_truncation_totals_and_ignores_text_clamping() -> None:
    summaries = [
        _summary(
            f"p{index:02d}",
            health=Health(
                level=HealthLevel.FAILING if index == 0 else HealthLevel.GOOD,
                reasons=[
                    HealthReason(source="checks", level=HealthLevel.FAILING, message=f"reason-{r}") for r in range(3)
                ],
            ),
        )
        for index in range(4)
    ]
    services = [
        ProjectServiceStatus(
            project_id=f"p{index:02d}",
            service_id=f"s{svc}",
            label="S",
            state="running",
            host="127.0.0.1",
            port=40000 + index * 10 + svc,
            machine="box",
            owner="dashboard",
        )
        for index in range(4)
        for svc in range(3)
    ]
    deployments = [
        DeploymentStatus(
            project_id="p00",
            deployment_id=f"d{dep}",
            label="D",
            url="https://demo.example.com",
            environment="production",
            health="down",
            error="e" * 500,
        )
        for dep in range(3)
    ]

    # Text clamping alone does not flip `truncated`.
    untruncated = build_fleet_snapshot(
        summaries[:1],
        services=services[:1],
        deployments=deployments[:1],
        machine="box",
        loaded=True,
    )
    assert untruncated.truncated is False
    assert untruncated.projects[0].deployments[0].error is not None
    assert len(untruncated.projects[0].deployments[0].error) == 256

    # Collection bounds set `truncated=True` while `totals` still counts the full inventory.
    bounded = build_fleet_snapshot(
        summaries,
        services=services,
        deployments=deployments,
        machine="box",
        loaded=True,
        max_projects=2,
        max_services_per_project=2,
        max_deployments_per_project=1,
        max_health_reasons=2,
    )
    assert bounded.truncated is True
    assert bounded.totals.model_dump() == {
        "projects": 4,
        "failing": 1,
        "running_services": 12,
        "deployments_down": 3,
    }
    assert [project.id for project in bounded.projects] == ["p00", "p01"]
    assert len(bounded.projects[0].health_reasons) == 2
    assert len(bounded.projects[0].services) == 2
    assert len(bounded.projects[0].deployments) == 1

    # Global service/deployment caps also trigger `truncated`.
    globally_capped = build_fleet_snapshot(
        summaries[:2],
        services=services[:6],
        deployments=deployments,
        machine="box",
        loaded=True,
        max_total_services=3,
        max_total_deployments=2,
    )
    assert globally_capped.truncated is True
    assert sum(len(p.services) for p in globally_capped.projects) == 3
    assert sum(len(p.deployments) for p in globally_capped.projects) == 2


# --- token validation ---


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "short-token",
        "a" * MIN_SNAPSHOT_TOKEN_LENGTH,  # insufficient distinct chars
        "AbcDef1234567890" + " " + "ZyXwVu9876543210",  # whitespace
        "AbcDef1234567890\nZyXwVu98765432101234",  # newline
        "AbcDef1234567890éZyXwVu98765432101234",  # non-ASCII
        ("Abc12345" * ((MAX_SNAPSHOT_TOKEN_LENGTH // 8) + 2)),  # too long
    ],
)
def test_validate_snapshot_token_rejects_weak_or_malformed_tokens_without_echoing(bad_token: str) -> None:
    with pytest.raises(ValueError) as failure:
        validate_snapshot_token(bad_token)
    if len(bad_token) >= 6:
        assert bad_token not in str(failure.value)


def test_secret_token_never_leaks_and_handles_non_ascii_candidates() -> None:
    secret = SecretToken(SYNTH_TOKEN)
    assert SYNTH_TOKEN not in repr(secret)
    assert SYNTH_TOKEN not in str(secret)
    assert secret.matches(SYNTH_TOKEN) is True
    assert secret.matches("wrong" + SYNTH_TOKEN[5:]) is False
    assert secret.matches("café-non-ascii-token-0123456789abcdef") is False
    assert secret.matches("x" * (MAX_SNAPSHOT_TOKEN_LENGTH + 10)) is False


# --- API authentication, negative routing, and isolation ---


@pytest.fixture
def core_snapshot_client(make_runtime: Callable[[], Runtime]) -> Iterator[tuple[Runtime, TestClient]]:
    runtime = make_runtime()
    ready = asyncio.Event()
    ready.set()
    app = create_snapshot_app(runtime, bearer_token=SYNTH_TOKEN, ready=ready)
    with TestClient(app, base_url=SNAPSHOT_URL) as client:
        yield runtime, client


def test_snapshot_app_validates_allowed_hosts(make_runtime: Callable[[], Runtime]) -> None:
    with pytest.raises(ValueError, match="at least one allowed host"):
        create_snapshot_app(make_runtime(), bearer_token=SYNTH_TOKEN, allowed_hosts=[])
    with pytest.raises(ValueError, match="plain host name"):
        create_snapshot_app(make_runtime(), bearer_token=SYNTH_TOKEN, allowed_hosts=["*"])


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": f"Basic {SYNTH_TOKEN}"},
        {"Authorization": f"Bearer  {SYNTH_TOKEN}"},
        {"Authorization": f"Bearer {SYNTH_TOKEN} extra"},
        {"Authorization": "Bearer wrong-token-0123456789abcdef0123456789"},
        {"Authorization": "Bearer " + ("A" * (MAX_SNAPSHOT_TOKEN_LENGTH + 5))},
    ],
)
def test_unauthenticated_snapshot_requests_fail_with_401_and_security_headers(
    core_snapshot_client: tuple[Runtime, TestClient], headers: dict[str, str]
) -> None:
    _runtime, client = core_snapshot_client
    response = client.get("/api/fleet/snapshot", headers=headers)
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert SYNTH_TOKEN not in response.text


def test_non_ascii_authorization_header_returns_401_not_500(
    core_snapshot_client: tuple[Runtime, TestClient],
) -> None:
    _runtime, client = core_snapshot_client
    raw_headers = httpx.Headers(
        [(b"authorization", "Bearer café-non-ascii-0123456789abcdef01234567".encode("latin-1"))]
    )
    response = client.get("/api/fleet/snapshot", headers=raw_headers)
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.headers.get("cache-control") == "no-store"


def test_duplicate_authorization_headers_and_query_token_fail_auth(
    core_snapshot_client: tuple[Runtime, TestClient],
) -> None:
    _runtime, client = core_snapshot_client
    # Query-string token without Authorization header fails 401.
    query_only = client.get(f"/api/fleet/snapshot?token={SYNTH_TOKEN}")
    assert query_only.status_code == 401

    # Query string even WITH valid Authorization header is rejected 400.
    query_with_auth = client.get(f"/api/fleet/snapshot?token={SYNTH_TOKEN}", headers=AUTH_HEADERS)
    assert query_with_auth.status_code == 400
    assert query_with_auth.headers.get("cache-control") == "no-store"

    # Duplicate Authorization headers are rejected 401.
    dup_headers = httpx.Headers(
        [
            ("Authorization", f"Bearer {SYNTH_TOKEN}"),
            ("Authorization", f"Bearer {SYNTH_TOKEN}"),
        ]
    )
    assert client.get("/api/fleet/snapshot", headers=dup_headers).status_code == 401


@pytest.mark.parametrize(
    "origin",
    ["https://evil.example", "http://127.0.0.1:5173", "http://localhost:8760", "null", ""],
)
def test_snapshot_surface_rejects_browser_origins_even_with_valid_token(
    core_snapshot_client: tuple[Runtime, TestClient], origin: str
) -> None:
    _runtime, client = core_snapshot_client
    response = client.get("/api/fleet/snapshot", headers={**AUTH_HEADERS, "Origin": origin})
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers
    assert response.headers.get("cache-control") == "no-store"


def test_mutating_action_config_and_unmounted_routes_are_unreachable_on_snapshot_surface(
    core_snapshot_client: tuple[Runtime, TestClient],
) -> None:
    runtime, client = core_snapshot_client

    # Unauthenticated calls to mutating routes fail 401.
    assert client.post("/api/services/gallery/actions/ping", json={}).status_code == 401
    assert client.put("/api/services/gallery/config", json={}).status_code == 401

    # Authenticated non-GET calls fail 403 (read-only surface) before any handler runs.
    assert client.post("/api/services/gallery/actions/ping", json={}, headers=AUTH_HEADERS).status_code == 403
    assert client.put("/api/services/gallery/config", json={}, headers=AUTH_HEADERS).status_code == 403
    assert client.post("/api/fleet/snapshot", json={}, headers=AUTH_HEADERS).status_code == 403
    assert client.put("/api/fleet/snapshot", json={}, headers=AUTH_HEADERS).status_code == 403
    assert client.patch("/api/fleet/snapshot", json={}, headers=AUTH_HEADERS).status_code == 403
    assert client.delete("/api/fleet/snapshot", headers=AUTH_HEADERS).status_code == 403
    assert client.options("/api/fleet/snapshot", headers=AUTH_HEADERS).status_code == 403
    assert client.head("/api/fleet/snapshot", headers=AUTH_HEADERS).status_code == 403

    # Authenticated GETs to non-snapshot routes return 404 (not mounted).
    for path in (
        "/api/services",
        "/api/services/gallery/state",
        "/api/services/gallery/config",
        "/api/projects",
        "/api/report.json",
        "/api/health",
        "/openapi.json",
        "/docs",
        "/redoc",
    ):
        response = client.get(path, headers=AUTH_HEADERS)
        assert response.status_code == 404, path
        assert response.headers.get("cache-control") == "no-store"

    # WebSockets are denied: 401 unauthenticated, 403 authenticated.
    with (
        pytest.raises(WebSocketDenialResponse) as unauth_ws,
        client.websocket_connect("ws://127.0.0.1:8762/api/events"),
    ):
        pytest.fail("unauthenticated websocket must not connect")
    assert unauth_ws.value.status_code == 401

    with (
        pytest.raises(WebSocketDenialResponse) as auth_ws,
        client.websocket_connect("ws://127.0.0.1:8762/api/events", headers=AUTH_HEADERS),
    ):
        pytest.fail("authenticated websocket must not connect on snapshot surface")
    assert auth_ws.value.status_code == 403

    # Host header mismatch fails 400.
    assert client.get("/api/fleet/snapshot", headers={**AUTH_HEADERS, "Host": "evil.example"}).status_code == 400

    # Minimal runtime without ProjectsService returns 503 (never 500 KeyError).
    assert client.get("/api/fleet/snapshot", headers=AUTH_HEADERS).status_code == 503
    assert runtime.services["gallery"].state.model_dump()["pings"] == 0


def test_snapshot_endpoint_returns_503_until_ready_event_is_set(make_runtime: Callable[[], Runtime]) -> None:
    ready = asyncio.Event()
    app = create_snapshot_app(make_runtime(), bearer_token=SYNTH_TOKEN, ready=ready)
    with TestClient(app, base_url=SNAPSHOT_URL) as client:
        response = client.get("/api/fleet/snapshot", headers=AUTH_HEADERS)
        assert response.status_code == 503
        assert response.headers.get("cache-control") == "no-store"


# --- full synthetic integration test (projects + git + checks + live bound port + deployments) ---


async def test_authenticated_snapshot_projects_canonical_origin_git_gates_actual_port_and_deployments(
    data_paths: DataPaths,
    tmp_path: Path,
    make_project: Callable[..., Path],
    git: Git,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(GitHubService, "_poll_round", AsyncMock())
    server_script = """
import http.server
import sys

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass

http.server.HTTPServer((sys.argv[1], int(sys.argv[2])), Handler).serve_forever()
"""
    manifest_extra = f"""
[[checks]]
id = "unit"
label = "Unit"
argv = ["{PYTHON}", "-c", "print('ok')"]
stage = "commit"

[[services]]
id = "web"
label = "Web"
argv = ["{PYTHON}", "scripts/srv.py", "{{host}}", "{{port}}"]
port = {{ policy = "dynamic" }}
ready = {{ kind = "http", path = "/health" }}
open = "/"

[[services]]
id = "idle"
label = "Idle"
argv = ["{PYTHON}", "-c", "pass"]
port = {{ policy = "dynamic" }}

[[deployments]]
id = "sso-app"
label = "SSO App"
url = "https://sso-app.example.com"
machine = "vps-synth"
health = {{ path = "/health" }}

[[deployments]]
id = "redirect-ok"
label = "Redirect OK"
url = "https://redir.example.com"
machine = "vps-synth"
health = {{ path = "/health", follow_redirects = true }}
"""
    repo = make_project("Demo", manifest=MANIFEST + manifest_extra, extra={"scripts/srv.py": server_script})
    git(repo, "remote", "add", "origin", "https://alice:ghp_SuperSecretToken12345@github.com/Poipoi300/Demo.git")
    head_sha = git(repo, "rev-parse", "HEAD")

    runtime = build_runtime(data_paths)
    await runtime.open()
    await runtime.db.kv_put("config", "discovery", {"roots": [str(tmp_path / "none")]})
    await runtime.db.kv_put("config", "services", {"external_scan_s": 600, "deployment_check_s": 3600})
    await runtime.db.kv_put("config", "projects", {"machine_label": "worker-synth"})
    await runtime.start()
    try:
        discovery = runtime.services["discovery"]
        projects = runtime.services["projects"]
        git_service = runtime.services["git"]
        checks = runtime.services["checks"]
        project_services = runtime.services["services"]
        jobs = runtime.services["jobs"]
        assert isinstance(discovery, DiscoveryService)
        assert isinstance(projects, ProjectsService)
        assert isinstance(git_service, GitService)
        assert isinstance(checks, ChecksService)
        assert isinstance(project_services, ProjectServicesService)
        assert isinstance(jobs, JobsService)

        await discovery.add_project(PathInput(path=str(repo)))
        await git_service.refresh(projects.record("demo"))

        # Run gate check and verify passing gate status.
        check_job = await checks.run(RunChecksInput(project_id="demo"))
        assert (await jobs.wait(check_job.job_id)).status is JobStatus.SUCCEEDED

        # Launch the service on an actual dynamic loopback port.
        launch_job = await project_services.launch(ProjectRef(project_id="demo"))
        assert (await jobs.wait(launch_job.job_id)).status is JobStatus.SUCCEEDED
        live_svc = next(s for s in project_services.state.services if s.service_id == "web")
        assert live_svc.port is not None

        # Probe deployments: sso-app returns 302 -> login 200 (must be down); redirect-ok follows 302 -> 200 (up).
        with respx.mock(assert_all_called=False) as router:
            router.get("https://sso-app.example.com/health").mock(
                return_value=httpx.Response(302, headers={"Location": "https://sso.example.com/login"})
            )
            router.get("https://sso.example.com/login").mock(return_value=httpx.Response(200, text="login"))
            router.get("https://redir.example.com/health").mock(
                return_value=httpx.Response(302, headers={"Location": "https://redir.example.com/ready"})
            )
            router.get("https://redir.example.com/ready").mock(return_value=httpx.Response(200, text="ok"))
            await project_services.check_deployments(NoInput())

        # Hide project in local UI and confirm snapshot still reports it (with hidden=True) and its bound port.
        await projects.save_settings(SettingsInput(project_id="demo", settings=ProjectSettings(hidden=True)))

        ready = asyncio.Event()
        ready.set()
        app = create_snapshot_app(runtime, bearer_token=SYNTH_TOKEN, ready=ready)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=SNAPSHOT_URL) as client:
            response = await client.get("/api/fleet/snapshot", headers=AUTH_HEADERS)
            assert response.status_code == 200
            assert response.headers.get("cache-control") == "no-store"
            assert response.headers.get("x-content-type-options") == "nosniff"
            payload = response.json()

        assert payload["schema_version"] == 1
        assert payload["machine"] == "worker-synth"
        assert payload["loaded"] is True
        assert payload["truncated"] is False
        assert payload["totals"] == {
            "projects": 1,
            "failing": 0,
            "running_services": 1,
            "deployments_down": 1,
        }
        [proj] = payload["projects"]
        assert proj["id"] == "demo" and proj["hidden"] is True
        assert "path" not in proj
        assert proj["git"]["canonical_origin"] == "github.com/poipoi300/demo"
        assert proj["git"]["github_repo"] == "poipoi300/demo"
        assert proj["git"]["branch"] == "main"
        assert proj["git"]["head_sha"] == head_sha
        assert proj["gates"]["checks_result"] == "passing"
        assert proj["gates"]["checks_passed"] == 1 and proj["gates"]["checks_total"] == 1

        svcs = {s["id"]: s for s in proj["services"]}
        assert svcs["web"]["state"] == "running"
        assert svcs["web"]["owner"] == "dashboard"
        assert svcs["web"]["port"] == live_svc.port
        assert svcs["idle"]["state"] == "stopped" and svcs["idle"]["port"] is None

        deps = {d["id"]: d for d in proj["deployments"]}
        assert deps["sso-app"]["health"] == "down" and deps["sso-app"]["status_code"] == 302
        assert deps["redirect-ok"]["health"] == "up" and deps["redirect-ok"]["status_code"] == 200

        wire_text = json.dumps(payload)
        assert "ghp_SuperSecretToken12345" not in wire_text
        assert str(repo) not in wire_text
        assert SYNTH_TOKEN not in wire_text

        await project_services.stop_all(NoInput())
        await wait_for(lambda: all(s.state == "stopped" for s in project_services.state.services))

        # Re-query snapshot after stop_all: previously bound port must clear to None.
        async with httpx.AsyncClient(transport=transport, base_url=SNAPSHOT_URL) as client:
            after_stop = (await client.get("/api/fleet/snapshot", headers=AUTH_HEADERS)).json()
        stopped_svcs = {s["id"]: s for s in after_stop["projects"][0]["services"]}
        assert stopped_svcs["web"]["state"] == "stopped" and stopped_svcs["web"]["port"] is None
        assert after_stop["totals"]["running_services"] == 0
    finally:
        await runtime.stop()


# --- real loopback uvicorn check (IPv6 Host bracketing + raw WS denial) ---


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def _serving_snapshot(app: Any) -> Iterator[int]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            proxy_headers=False,
            ws="websockets",
            lifespan="off",
        )
    )
    thread = threading.Thread(target=lambda: asyncio.run(server.serve()), name="test-snapshot", daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert time.monotonic() < deadline, "the snapshot test server never started"
        time.sleep(0.05)
    try:
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=30)


def _raw_ws_handshake(port: int, *, host: str, token: str | None) -> int:
    ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
    lines = [
        "GET /api/events HTTP/1.1",
        f"Host: {host}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {ws_key}",
        "Sec-WebSocket-Version: 13",
        *([f"Authorization: Bearer {token}"] if token is not None else []),
    ]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        reply = connection.recv(4096)
    return int(reply.split(b" ", 2)[1])


def test_real_loopback_snapshot_server_denies_ws_handshakes_and_accepts_ipv6_host(
    make_runtime: Callable[[], Runtime],
) -> None:
    ready = asyncio.Event()
    ready.set()
    app = create_snapshot_app(make_runtime(), bearer_token=SYNTH_TOKEN, ready=ready)
    with _serving_snapshot(app) as port:
        local = f"127.0.0.1:{port}"
        assert _raw_ws_handshake(port, host=local, token=None) == 401
        assert _raw_ws_handshake(port, host=local, token=SYNTH_TOKEN) == 403
        assert _raw_ws_handshake(port, host="evil.example", token=SYNTH_TOKEN) == 400
        # IPv6 bracketed Host is accepted by TrustedHostMiddleware (reaches handler -> 503 on core runtime).
        reply = httpx.get(
            f"http://127.0.0.1:{port}/api/fleet/snapshot",
            headers={**AUTH_HEADERS, "Host": f"[::1]:{port}"},
            timeout=5,
        )
        assert reply.status_code == 503
