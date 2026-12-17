"""Host-local dashboard configuration: settings tied to one machine, not synced with state backups.

Precedence for each setting:
1. Environment variable (e.g. `FORGE_DASHBOARD_RESERVED_PORTS`, `FORGE_DASHBOARD_SNAPSHOT_TOKEN`)
2. `<data_dir>/host.toml`
3. Built-in default
"""

from __future__ import annotations

import hmac
import os
import re
import stat
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from forge_dashboard.core.hosts import is_loopback_host, parse_host_name
from forge_dashboard.core.paths import DataPaths

DEFAULT_RESERVED_PORTS: tuple[int, ...] = (8000, 8317)
DEFAULT_SNAPSHOT_PORT = 8762
RESERVED_PORTS_ENV = "FORGE_DASHBOARD_RESERVED_PORTS"
SNAPSHOT_TOKEN_ENV = "FORGE_DASHBOARD_SNAPSHOT_TOKEN"
SNAPSHOT_TOKEN_FILE_ENV = "FORGE_DASHBOARD_SNAPSHOT_TOKEN_FILE"
SNAPSHOT_SECRET_ENV_VARS: tuple[str, ...] = (SNAPSHOT_TOKEN_ENV, SNAPSHOT_TOKEN_FILE_ENV)

MIN_SNAPSHOT_TOKEN_LENGTH = 32
MAX_SNAPSHOT_TOKEN_LENGTH = 1024
MIN_SNAPSHOT_TOKEN_DISTINCT_CHARS = 8
MAX_TOKEN_FILE_BYTES = 4096

_INT_TOKEN = re.compile(r"-?[0-9]+")
_NON_SEQUENCE_TYPES = (str, bytes, bytearray, memoryview, Mapping)

PortNumber = Annotated[StrictInt, Field(ge=1, le=65535)]


class HostConfigError(ValueError):
    """Host-local configuration file or environment override could not be parsed or validated."""


def validate_snapshot_token(token: str) -> str:
    """Validate a snapshot bearer token without ever echoing its value in error messages.

    Raises:
        ValueError: when the token is too short, too long, contains whitespace/non-ASCII characters,
            or lacks minimal character diversity.
    """
    if len(token) < MIN_SNAPSHOT_TOKEN_LENGTH:
        raise ValueError(f"snapshot bearer token must be at least {MIN_SNAPSHOT_TOKEN_LENGTH} characters")
    if len(token) > MAX_SNAPSHOT_TOKEN_LENGTH:
        raise ValueError(f"snapshot bearer token must be at most {MAX_SNAPSHOT_TOKEN_LENGTH} characters")
    if any(not (0x21 <= ord(char) <= 0x7E) for char in token):
        raise ValueError("snapshot bearer token must contain only printable non-whitespace ASCII characters")
    if len(set(token)) < MIN_SNAPSHOT_TOKEN_DISTINCT_CHARS:
        raise ValueError(
            f"snapshot bearer token must contain at least {MIN_SNAPSHOT_TOKEN_DISTINCT_CHARS} distinct characters"
        )
    return token


class SecretToken:
    """Opaque bearer token wrapper whose repr/str never reveal the secret."""

    __slots__ = ("_encoded",)

    def __init__(self, token: str) -> None:
        validated = validate_snapshot_token(token)
        self._encoded = validated.encode("utf-8")

    def matches(self, candidate: str) -> bool:
        if len(candidate) > MAX_SNAPSHOT_TOKEN_LENGTH:
            return False
        # Compare UTF-8 bytes so non-ASCII inputs never raise TypeError from hmac.compare_digest.
        return hmac.compare_digest(candidate.encode("utf-8"), self._encoded)

    def __repr__(self) -> str:
        return "SecretToken(<redacted>)"

    def __str__(self) -> str:
        return "<redacted>"


class SnapshotHostConfig(BaseModel):
    """Opt-in host-local settings for the dedicated read-only fleet snapshot listener.

    Raw bearer tokens are intentionally forbidden here; supply the token via
    `FORGE_DASHBOARD_SNAPSHOT_TOKEN`, `FORGE_DASHBOARD_SNAPSHOT_TOKEN_FILE`, or `token_file`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    enabled: StrictBool = False
    host: str = "127.0.0.1"
    port: PortNumber = DEFAULT_SNAPSHOT_PORT
    allowed_hosts: tuple[str, ...] = ()
    token_file: str | None = None

    @field_validator("host", mode="after")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        return parse_host_name(value)

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _reject_non_sequence_hosts(cls, value: object) -> object:
        if isinstance(value, _NON_SEQUENCE_TYPES):
            raise ValueError("allowed_hosts must be a list of host names or IP addresses")
        return value

    @field_validator("allowed_hosts", mode="after")
    @classmethod
    def _normalize_allowed_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted({parse_host_name(host) for host in value}))

    @field_validator("token_file", mode="after")
    @classmethod
    def _validate_token_file(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("token_file must not be empty")
        return stripped

    @model_validator(mode="after")
    def _require_allowed_hosts_beyond_loopback(self) -> Self:
        if self.enabled and not is_loopback_host(self.host) and not self.allowed_hosts:
            raise ValueError("snapshot.allowed_hosts must name at least one host when binding beyond loopback")
        return self


class HostConfig(BaseModel):
    """Host-local settings for one machine running the dashboard."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    reserved_ports: tuple[PortNumber, ...] = DEFAULT_RESERVED_PORTS
    snapshot: SnapshotHostConfig | None = None

    @field_validator("reserved_ports", mode="before")
    @classmethod
    def _reject_non_sequence(cls, value: object) -> object:
        if isinstance(value, _NON_SEQUENCE_TYPES):
            raise ValueError("reserved_ports must be a list of port integers")
        return value

    @field_validator("reserved_ports", mode="after")
    @classmethod
    def _normalize_reserved_ports(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        return tuple(sorted(set(value)))

    @property
    def effective_reserved_ports(self) -> tuple[int, ...]:
        """Reserved ports plus the opt-in snapshot listener port when enabled."""
        if self.snapshot is not None and self.snapshot.enabled:
            return tuple(sorted({*self.reserved_ports, self.snapshot.port}))
        return self.reserved_ports


def validate_reserved_ports(ports: Iterable[int]) -> tuple[int, ...]:
    """Validate and normalize an explicit iterable of reserved port numbers."""
    if isinstance(ports, _NON_SEQUENCE_TYPES):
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


def _read_token_file(file_path: Path, source_label: str) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(file_path, flags)
    except PermissionError as error:
        if file_path.is_dir():
            raise HostConfigError(f"{source_label}: token file {file_path} must be a regular file") from None
        raise HostConfigError(f"{source_label}: cannot open token file {file_path}: {error}") from None
    except OSError as error:
        raise HostConfigError(f"{source_label}: cannot open token file {file_path}: {error}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise HostConfigError(f"{source_label}: token file {file_path} must be a regular file")
        if os.name == "posix" and (info.st_mode & 0o077) != 0:
            raise HostConfigError(
                f"{source_label}: token file {file_path} must not be group- or world-accessible (expected 0600 or 0400)"
            )
        if info.st_size > MAX_TOKEN_FILE_BYTES:
            raise HostConfigError(
                f"{source_label}: token file {file_path} exceeds maximum size of {MAX_TOKEN_FILE_BYTES} bytes"
            )
        chunks = bytearray()
        while len(chunks) <= MAX_TOKEN_FILE_BYTES:
            chunk = os.read(fd, MAX_TOKEN_FILE_BYTES + 1 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > MAX_TOKEN_FILE_BYTES:
            raise HostConfigError(
                f"{source_label}: token file {file_path} exceeds maximum size of {MAX_TOKEN_FILE_BYTES} bytes"
            )
    except OSError as error:
        raise HostConfigError(f"{source_label}: cannot read token file {file_path}: {error}") from None
    finally:
        os.close(fd)
    try:
        text = chunks.decode("utf-8")
    except UnicodeDecodeError:
        raise HostConfigError(f"{source_label}: token file {file_path} is not valid UTF-8") from None
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    return text


def resolve_snapshot_token(
    config: SnapshotHostConfig,
    *,
    paths: DataPaths | None = None,
    environ: Mapping[str, str] | None = None,
) -> SecretToken:
    """Resolve and validate the snapshot bearer token from env or token file without echoing secrets."""
    env = os.environ if environ is None else environ
    if SNAPSHOT_TOKEN_ENV in env:
        try:
            return SecretToken(env[SNAPSHOT_TOKEN_ENV])
        except ValueError as error:
            raise HostConfigError(f"{SNAPSHOT_TOKEN_ENV}: {error}") from None

    if SNAPSHOT_TOKEN_FILE_ENV in env:
        raw_path = env[SNAPSHOT_TOKEN_FILE_ENV].strip()
        if not raw_path:
            raise HostConfigError(f"{SNAPSHOT_TOKEN_FILE_ENV}: path must not be empty")
        file_path = Path(raw_path)
        source_label = SNAPSHOT_TOKEN_FILE_ENV
    elif config.token_file is not None:
        candidate = Path(config.token_file)
        resolved_paths = DataPaths.default(env) if paths is None else paths
        file_path = candidate if candidate.is_absolute() else resolved_paths.root / candidate
        source_label = "snapshot.token_file"
    else:
        raise HostConfigError(
            f"snapshot listener requires {SNAPSHOT_TOKEN_ENV}, {SNAPSHOT_TOKEN_FILE_ENV}, or snapshot.token_file"
        )

    token_text = _read_token_file(file_path, source_label)
    try:
        return SecretToken(token_text)
    except ValueError as error:
        raise HostConfigError(f"{source_label}: {error}") from None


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
