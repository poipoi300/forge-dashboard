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
    RESERVED_PORTS_ENV,
    HostConfig,
    HostConfigError,
    load_host_config,
    parse_reserved_ports_env,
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
    assert config.model_dump(mode="json") == {"reserved_ports": [8000, 8317]}
    assert HostConfig.model_validate_json(config.model_dump_json()) == config

    empty = HostConfig(reserved_ports=())
    assert empty.model_dump(mode="json") == {"reserved_ports": []}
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
