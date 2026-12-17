"""Host-local dashboard configuration: defaults, host.toml, env overrides, validation, and port allocation."""

from __future__ import annotations

import os
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from forge_dashboard.core.host_config import (
    DEFAULT_RESERVED_PORTS,
    DEFAULT_SNAPSHOT_PORT,
    RESERVED_PORTS_ENV,
    SNAPSHOT_TOKEN_ENV,
    SNAPSHOT_TOKEN_FILE_ENV,
    HostConfig,
    HostConfigError,
    SnapshotHostConfig,
    load_host_config,
    parse_reserved_ports_env,
    resolve_snapshot_token,
    validate_reserved_ports,
)
from forge_dashboard.core.paths import DATA_DIR_ENV, DataPaths
from forge_dashboard.process import ports
from forge_dashboard.runner import specs as runner_specs
from forge_dashboard.services import project_services


def test_supervisors_do_not_define_hardcoded_reserved_ports_constants() -> None:
    assert not hasattr(runner_specs, "RESERVED_PORTS")
    assert not hasattr(project_services, "RESERVED_PORTS")


def test_defaults_preserve_existing_reserved_ports_and_round_trip_json(data_paths: DataPaths) -> None:
    config = load_host_config(data_paths, environ={})
    assert config.reserved_ports == DEFAULT_RESERVED_PORTS == (8000, 8317)
    assert config.snapshot is None
    assert config.effective_reserved_ports == (8000, 8317)
    assert config.model_dump(mode="json") == {"reserved_ports": [8000, 8317], "snapshot": None}
    assert HostConfig.model_validate_json(config.model_dump_json()) == config

    empty = HostConfig(reserved_ports=())
    assert empty.model_dump(mode="json") == {"reserved_ports": [], "snapshot": None}
    assert HostConfig.model_validate_json(empty.model_dump_json()) == empty

    with pytest.raises(ValidationError):
        config.reserved_ports = (9000,)  # type: ignore[misc]


def test_host_toml_configures_and_normalizes_reserved_ports(data_paths: DataPaths) -> None:
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text("# comment only\n", encoding="utf-8")
    assert load_host_config(data_paths, environ={}).reserved_ports == DEFAULT_RESERVED_PORTS

    data_paths.host_config.write_text("reserved_ports = [9100, 9000, 9100]\n", encoding="utf-8")
    assert load_host_config(data_paths, environ={}).reserved_ports == (9000, 9100)

    data_paths.host_config.write_text("reserved_ports = []\n", encoding="utf-8")
    assert load_host_config(data_paths, environ={}).reserved_ports == ()


def test_env_override_takes_precedence_over_host_toml_and_allows_empty_clear(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text("reserved_ports = [9100]\n", encoding="utf-8")

    assert load_host_config(data_paths, environ={RESERVED_PORTS_ENV: "9201, 9200, 9201"}).reserved_ports == (
        9200,
        9201,
    )
    assert load_host_config(data_paths, environ={RESERVED_PORTS_ENV: ""}).reserved_ports == ()
    assert load_host_config(data_paths, environ={RESERVED_PORTS_ENV: "   "}).reserved_ports == ()

    # Env override still fails loudly when host.toml itself is invalid.
    data_paths.host_config.write_text("reserved_ports = [0]\n", encoding="utf-8")
    with pytest.raises(HostConfigError, match=r"host\.toml"):
        load_host_config(data_paths, environ={RESERVED_PORTS_ENV: "9200"})

    # When paths is omitted, FORGE_DASHBOARD_DATA_DIR is resolved from the provided environ mapping.
    data_paths.host_config.write_text("reserved_ports = [9300]\n", encoding="utf-8")
    assert load_host_config(environ={DATA_DIR_ENV: str(data_paths.root)}).reserved_ports == (9300,)

    monkeypatch.setenv(DATA_DIR_ENV, str(data_paths.root))
    monkeypatch.setenv(RESERVED_PORTS_ENV, "1,65535")
    assert load_host_config().reserved_ports == (1, 65535)


@pytest.mark.parametrize(
    "raw",
    [
        ",",
        "8000,",
        ",8000",
        "8000,,8317",
        "8000 8317",
        "+8000",
        "8_000",
        "8000.0",
        "abc",
        "0",
        "-1",
        "65536",
        "99999",
        "\u0668\u0660\u0660\u0660",
        "\uff18\uff10\uff10\uff10",
        "9" * 5000,
    ],
)
def test_invalid_env_reserved_ports_raise_host_config_error(raw: str, data_paths: DataPaths) -> None:
    with pytest.raises(HostConfigError, match=RESERVED_PORTS_ENV):
        parse_reserved_ports_env(raw)
    with pytest.raises(HostConfigError, match=RESERVED_PORTS_ENV):
        load_host_config(data_paths, environ={RESERVED_PORTS_ENV: raw})


@pytest.mark.parametrize(
    "toml_text",
    [
        "reserved_ports = [0]\n",
        "reserved_ports = [-1]\n",
        "reserved_ports = [65536]\n",
        "reserved_ports = [true]\n",
        "reserved_ports = [false]\n",
        'reserved_ports = ["8000"]\n',
        "reserved_ports = [8000.0]\n",
        "reserved_ports = 8000\n",
        'reserved_ports = "8000"\n',
        "reserved_ports = { port = 8000 }\n",
        "reserved_port = [8000]\n",
        "reserved_ports = [\n",
    ],
)
def test_invalid_host_toml_raises_host_config_error(toml_text: str, data_paths: DataPaths) -> None:
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text(toml_text, encoding="utf-8")
    with pytest.raises(HostConfigError, match=r"host\.toml"):
        load_host_config(data_paths, environ={})


def test_unreadable_or_broken_host_toml_raises_host_config_error(data_paths: DataPaths) -> None:
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_bytes(b"\xff\xfe")
    with pytest.raises(HostConfigError, match="cannot read host config"):
        load_host_config(data_paths, environ={})
    data_paths.host_config.unlink()

    data_paths.host_config.mkdir()
    with pytest.raises(HostConfigError, match="cannot read host config"):
        load_host_config(data_paths, environ={})
    data_paths.host_config.rmdir()

    if os.name == "posix":
        data_paths.host_config.symlink_to(data_paths.root / "missing.toml")
        with pytest.raises(HostConfigError, match="cannot read host config"):
            load_host_config(data_paths, environ={})


def test_validate_reserved_ports_normalizes_and_rejects_invalid_values() -> None:
    assert validate_reserved_ports([9002, 9001, 9002]) == (9001, 9002)
    assert validate_reserved_ports(()) == ()

    bad_inputs: list[Any] = [
        "8000",
        b"8000",
        bytearray(b"8000"),
        memoryview(b"8000"),
        {"a": 8000},
        [True],
        [0],
        [65536],
        ["8000"],
    ]
    for bad in bad_inputs:
        with pytest.raises(HostConfigError):
            validate_reserved_ports(bad)
        with pytest.raises(ValidationError):
            HostConfig.model_validate({"reserved_ports": bad})


async def test_runtime_and_build_runtime_host_config_lifecycle(data_paths: DataPaths) -> None:
    from forge_dashboard.container import build_runtime
    from forge_dashboard.core.runtime import Runtime

    unopened = Runtime(data_paths)
    with pytest.raises(RuntimeError, match="loaded at startup"):
        _ = unopened.host_config

    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text("reserved_ports = [9100]\n", encoding="utf-8")
    injected = HostConfig(reserved_ports=(9300,))
    runtime = build_runtime(data_paths, host_config=injected)
    assert runtime.host_config == injected
    await runtime.open()
    try:
        assert runtime.host_config == injected
    finally:
        await runtime.stop()


def test_dynamic_allocation_skips_configured_reserved_ports_and_allows_unreserved_8000(
    data_paths: DataPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidates: Iterator[int] = iter([9100, 41234])

    class FakeSocket:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self._port = 0

        def __enter__(self) -> FakeSocket:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def bind(self, address: tuple[str, int]) -> None:
            assert address == ("0.0.0.0", 0)
            self._port = next(candidates)

        def getsockname(self) -> tuple[str, int]:
            return ("0.0.0.0", self._port)

    monkeypatch.setattr(ports, "port_has_listener", lambda _port: False)
    monkeypatch.setattr(ports, "_wildcard_bind_succeeds", lambda _port: True)
    monkeypatch.setattr(
        ports,
        "socket",
        SimpleNamespace(AF_INET=1, SOCK_STREAM=1, socket=FakeSocket),
    )

    # Host overrides reserved ports to [9100], leaving previously hardcoded 8000 unreserved.
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text("reserved_ports = [9100]\n", encoding="utf-8")
    reserved = load_host_config(data_paths, environ={}).reserved_ports

    assert ports.allocate_port(9100, reserved=reserved) == 41234
    assert ports.allocate_port(8000, reserved=reserved) == 8000


# --- opt-in snapshot host config and secret isolation ---


def test_snapshot_host_config_validation_and_port_reservation(data_paths: DataPaths) -> None:
    data_paths.root.mkdir(parents=True, exist_ok=True)
    # Disabled by default: snapshot port is NOT added to effective_reserved_ports.
    data_paths.host_config.write_text("[snapshot]\nenabled = false\nport = 8762\n", encoding="utf-8")
    disabled = load_host_config(data_paths, environ={})
    assert disabled.snapshot is not None and disabled.snapshot.enabled is False
    assert disabled.effective_reserved_ports == DEFAULT_RESERVED_PORTS

    # Enabled on loopback: allowed_hosts may be empty, and snapshot port is reserved.
    data_paths.host_config.write_text('[snapshot]\nenabled = true\nhost = "127.0.0.1"\nport = 8765\n', encoding="utf-8")
    enabled = load_host_config(data_paths, environ={})
    assert enabled.snapshot is not None and enabled.snapshot.enabled is True
    assert enabled.effective_reserved_ports == (8000, 8317, 8765)

    # Non-loopback enabled requires explicit allowed_hosts.
    data_paths.host_config.write_text('[snapshot]\nenabled = true\nhost = "0.0.0.0"\n', encoding="utf-8")
    with pytest.raises(HostConfigError, match="allowed_hosts"):
        load_host_config(data_paths, environ={})

    # Non-loopback enabled with normalized allowed_hosts succeeds.
    data_paths.host_config.write_text(
        '[snapshot]\nenabled = true\nhost = "0.0.0.0"\nallowed_hosts = ["Worker.LAN", "10.0.0.5", "worker.lan"]\n',
        encoding="utf-8",
    )
    lan_cfg = load_host_config(data_paths, environ={})
    assert lan_cfg.snapshot is not None
    assert lan_cfg.snapshot.port == DEFAULT_SNAPSHOT_PORT
    assert lan_cfg.snapshot.allowed_hosts == ("10.0.0.5", "worker.lan")

    # String allowed_hosts must not be coerced to single characters.
    data_paths.host_config.write_text('[snapshot]\nenabled = true\nallowed_hosts = "box"\n', encoding="utf-8")
    with pytest.raises(HostConfigError, match="allowed_hosts"):
        load_host_config(data_paths, environ={})

    # Empty host or token_file rejected.
    for bad_toml in (
        '[snapshot]\nenabled = true\nhost = ""\n',
        '[snapshot]\nenabled = true\ntoken_file = "   "\n',
        '[snapshot]\nenabled = "true"\n',
    ):
        data_paths.host_config.write_text(bad_toml, encoding="utf-8")
        with pytest.raises(HostConfigError):
            load_host_config(data_paths, environ={})


def test_raw_token_in_host_toml_is_rejected_without_echoing_secret(data_paths: DataPaths) -> None:
    secret = "TopSecretSnapshotToken-9f3a7c2e-4b8d-41a6-a5f0-0123456789ab"
    data_paths.root.mkdir(parents=True, exist_ok=True)
    data_paths.host_config.write_text(f'[snapshot]\nenabled = true\ntoken = "{secret}"\n', encoding="utf-8")
    with pytest.raises(HostConfigError) as failure:
        load_host_config(data_paths, environ={})
    assert secret not in str(failure.value)


def test_resolve_snapshot_token_precedence_permissions_and_crlf(data_paths: DataPaths) -> None:
    token_env = "EnvTokenValue-1234567890abcdef-9876543210fedcba"
    token_file_val = "FileTokenValue-abcdef0123456789-fedcba9876543210"
    data_paths.root.mkdir(parents=True, exist_ok=True)
    token_path = data_paths.root / "snapshot.token"
    token_path.write_bytes((token_file_val + "\r\n").encode("utf-8"))
    if os.name == "posix":
        token_path.chmod(0o600)

    cfg = SnapshotHostConfig(enabled=True, token_file="snapshot.token")

    # 1. Env token takes precedence over token_file.
    resolved_env = resolve_snapshot_token(cfg, paths=data_paths, environ={SNAPSHOT_TOKEN_ENV: token_env})
    assert resolved_env.matches(token_env) and not resolved_env.matches(token_file_val)

    # 2. Empty env var fails loudly rather than falling back to token_file.
    with pytest.raises(HostConfigError, match=SNAPSHOT_TOKEN_ENV):
        resolve_snapshot_token(cfg, paths=data_paths, environ={SNAPSHOT_TOKEN_ENV: ""})

    # 3. Relative snapshot.token_file resolves against data_paths.root and strips CRLF.
    resolved_rel = resolve_snapshot_token(cfg, paths=data_paths, environ={})
    assert resolved_rel.matches(token_file_val)

    # 4. Env token_file overrides config.token_file.
    other_token = "OtherFileToken-0011223344556677-8899aabbccddeeff"
    other_path = data_paths.root / "other.token"
    other_path.write_text(other_token + "\n", encoding="utf-8")
    if os.name == "posix":
        other_path.chmod(0o400)
    resolved_override = resolve_snapshot_token(
        cfg, paths=data_paths, environ={SNAPSHOT_TOKEN_FILE_ENV: str(other_path)}
    )
    assert resolved_override.matches(other_token)

    with pytest.raises(HostConfigError, match=SNAPSHOT_TOKEN_FILE_ENV):
        resolve_snapshot_token(cfg, paths=data_paths, environ={SNAPSHOT_TOKEN_FILE_ENV: "   "})

    # 5. Missing token source fails loudly.
    with pytest.raises(HostConfigError, match="snapshot listener requires"):
        resolve_snapshot_token(SnapshotHostConfig(enabled=True), paths=data_paths, environ={})

    # 6. POSIX rejects group- or world-accessible token files.
    if os.name == "posix":
        token_path.chmod(0o640)
        with pytest.raises(HostConfigError, match="group- or world-accessible"):
            resolve_snapshot_token(cfg, paths=data_paths, environ={})
        token_path.chmod(0o600)

    # 7. Directory, oversized, invalid UTF-8, and weak token files fail cleanly without echoing content.
    dir_path = data_paths.root / "token-dir"
    dir_path.mkdir()
    with pytest.raises(HostConfigError, match="regular file"):
        resolve_snapshot_token(SnapshotHostConfig(enabled=True, token_file=str(dir_path)), paths=data_paths, environ={})

    big_path = data_paths.root / "big.token"
    big_path.write_text("A" * 5000, encoding="utf-8")
    if os.name == "posix":
        big_path.chmod(0o600)
    with pytest.raises(HostConfigError, match="maximum size"):
        resolve_snapshot_token(SnapshotHostConfig(enabled=True, token_file=str(big_path)), paths=data_paths, environ={})

    bad_utf8 = data_paths.root / "bad.token"
    bad_utf8.write_bytes(b"\xff\xfe\xfd" * 16)
    if os.name == "posix":
        bad_utf8.chmod(0o600)
    with pytest.raises(HostConfigError, match="not valid UTF-8"):
        resolve_snapshot_token(SnapshotHostConfig(enabled=True, token_file=str(bad_utf8)), paths=data_paths, environ={})

    weak_secret = "weak-secret-123"
    token_path.write_text(weak_secret, encoding="utf-8")
    with pytest.raises(HostConfigError) as weak_err:
        resolve_snapshot_token(cfg, paths=data_paths, environ={})
    assert weak_secret not in str(weak_err.value)


def test_snapshot_secret_env_vars_are_stripped_from_children_but_forwarded_to_runner_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forge_dashboard.process import tree
    from forge_dashboard.supervisor.core import Endpoint

    token = "RunnerForwardToken-0123456789abcdef-fedcba9876543210"
    monkeypatch.setenv(SNAPSHOT_TOKEN_ENV, token)
    monkeypatch.setenv(SNAPSHOT_TOKEN_FILE_ENV, "/tmp/token-file")

    # Generic child environments never inherit snapshot secrets.
    assert SNAPSHOT_TOKEN_ENV not in tree.inherited_env()
    assert SNAPSHOT_TOKEN_FILE_ENV not in tree.inherited_env()
    assert SNAPSHOT_TOKEN_ENV not in tree.child_env()
    assert SNAPSHOT_TOKEN_FILE_ENV not in tree.child_env()

    # Runner captures and strips snapshot env vars from its own os.environ (protecting browser launches),
    # and forwards them explicitly only to `api`, never to `web`.
    from forge_dashboard.runner.__main__ import _capture_and_strip_snapshot_env

    captured = _capture_and_strip_snapshot_env()
    assert SNAPSHOT_TOKEN_ENV not in os.environ
    assert SNAPSHOT_TOKEN_FILE_ENV not in os.environ
    specs = {spec.name: spec for spec in runner_specs.dashboard_specs(dev=True, api_env=captured)}
    api_plan = specs["api"].plan(Endpoint("127.0.0.1", 8760), {})
    web_plan = specs["web"].plan(Endpoint("127.0.0.1", 8761), {"api": Endpoint("127.0.0.1", 8760)})
    assert api_plan.env[SNAPSHOT_TOKEN_ENV] == token
    assert api_plan.env[SNAPSHOT_TOKEN_FILE_ENV] == "/tmp/token-file"
    assert SNAPSHOT_TOKEN_ENV not in web_plan.env
    assert SNAPSHOT_TOKEN_FILE_ENV not in web_plan.env
    assert tree.child_env(api_plan.env)[SNAPSHOT_TOKEN_ENV] == token
    assert SNAPSHOT_TOKEN_ENV not in tree.child_env(web_plan.env)
