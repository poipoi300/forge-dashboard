"""Host-local dashboard configuration: settings tied to one machine, not synced with state backups.

Precedence for each setting:
1. Environment variable (e.g. `FORGE_DASHBOARD_RESERVED_PORTS`)
2. `<data_dir>/host.toml`
3. Built-in default
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable, Mapping
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator

from forge_dashboard.core.paths import DataPaths

DEFAULT_RESERVED_PORTS: tuple[int, ...] = (8000, 8317)
RESERVED_PORTS_ENV = "FORGE_DASHBOARD_RESERVED_PORTS"
_INT_TOKEN = re.compile(r"-?[0-9]+")
_NON_PORT_SEQUENCES = (str, bytes, bytearray, memoryview, Mapping)

PortNumber = Annotated[StrictInt, Field(ge=1, le=65535)]


class HostConfigError(ValueError):
    """Host-local configuration file or environment override could not be parsed or validated."""


class HostConfig(BaseModel):
    """Host-local settings for one machine running the dashboard."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reserved_ports: tuple[PortNumber, ...] = DEFAULT_RESERVED_PORTS

    @field_validator("reserved_ports", mode="before")
    @classmethod
    def _reject_non_sequence(cls, value: object) -> object:
        if isinstance(value, _NON_PORT_SEQUENCES):
            raise ValueError("reserved_ports must be a list of port integers")
        return value

    @field_validator("reserved_ports", mode="after")
    @classmethod
    def _normalize_reserved_ports(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        return tuple(sorted(set(value)))


def validate_reserved_ports(ports: Iterable[int]) -> tuple[int, ...]:
    """Validate and normalize an explicit iterable of reserved port numbers."""
    if isinstance(ports, _NON_PORT_SEQUENCES):
        raise HostConfigError("reserved_ports must be a list of port integers")
    try:
        return HostConfig.model_validate({"reserved_ports": list(ports)}).reserved_ports
    except ValidationError as error:
        raise HostConfigError(f"invalid reserved ports: {error}") from error


def parse_reserved_ports_env(raw: str) -> tuple[int, ...]:
    """Parse a comma-separated list of ports from `FORGE_DASHBOARD_RESERVED_PORTS`.

    An empty or whitespace-only string clears reserved ports for this host.
    """
    stripped = raw.strip()
    if not stripped:
        return ()
    parsed: list[int] = []
    for part in stripped.split(","):
        token = part.strip()
        if not _INT_TOKEN.fullmatch(token):
            raise HostConfigError(
                f"{RESERVED_PORTS_ENV}: invalid port {token!r}; expected comma-separated integers between 1 and 65535"
            )
        try:
            port = int(token)
        except ValueError as error:
            raise HostConfigError(f"{RESERVED_PORTS_ENV}: port {token!r} is out of range (1..65535)") from error
        if not 1 <= port <= 65535:
            raise HostConfigError(f"{RESERVED_PORTS_ENV}: port {port} must be between 1 and 65535")
        parsed.append(port)
    return tuple(sorted(set(parsed)))


def load_host_config(
    paths: DataPaths | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> HostConfig:
    """Read host-local configuration from `<data_dir>/host.toml` and environment overrides."""
    env = os.environ if environ is None else environ
    resolved_paths = DataPaths.default(env) if paths is None else paths
    config = HostConfig()
    config_path = resolved_paths.host_config
    if config_path.exists() or config_path.is_symlink():
        try:
            raw_text = config_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise HostConfigError(f"cannot read host config {config_path}: {error}") from error
        try:
            parsed = tomllib.loads(raw_text)
        except tomllib.TOMLDecodeError as error:
            raise HostConfigError(f"invalid TOML in host config {config_path}: {error}") from error
        try:
            config = HostConfig.model_validate(parsed)
        except ValidationError as error:
            raise HostConfigError(f"invalid host config {config_path}: {error}") from error
    if RESERVED_PORTS_ENV in env:
        return config.model_copy(update={"reserved_ports": parse_reserved_ports_env(env[RESERVED_PORTS_ENV])})
    return config
