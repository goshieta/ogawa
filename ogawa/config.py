"""Strict TOML configuration loading for ogawa."""

from __future__ import annotations

import ipaddress
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConfigError

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_SERVER_KEYS = {"listen", "timezone"}
_ACCESS_KEYS = {"allow_cidrs", "trusted_proxies"}
_TOP_LEVEL_KEYS = {"server", "access"}


@dataclass(frozen=True)
class ServerConfig:
    listen: str
    listen_host: str
    listen_port: int
    timezone: str

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class AccessConfig:
    allow_cidrs: tuple[IPNetwork, ...]
    trusted_proxies: tuple[IPNetwork, ...]


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    access: AccessConfig


def parse_listen(value: object) -> tuple[str, int]:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("server.listen must be a non-empty 'host:port' string")
    raw = value.strip()
    if raw.startswith("["):
        closing = raw.find("]")
        if closing == -1 or closing + 2 > len(raw) or raw[closing + 1] != ":":
            raise ConfigError(f"invalid listen address: {value!r}")
        host = raw[1:closing]
        port_text = raw[closing + 2 :]
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ConfigError(f"invalid listen IPv6 address: {value!r}") from exc
    else:
        if ":" not in raw:
            raise ConfigError(f"invalid listen address (expected host:port): {value!r}")
        host, port_text = raw.rsplit(":", 1)
        if ":" in host:
            raise ConfigError(f"IPv6 listen addresses must use [address]:port: {value!r}")
        try:
            ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise ConfigError(f"invalid listen IPv4 address: {value!r}") from exc
    if not port_text.isdigit():
        raise ConfigError(f"invalid listen port: {value!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ConfigError(f"listen port out of range: {port}")
    return host, port


def _parse_timezone(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError("server.timezone must be a non-empty IANA timezone string")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"invalid server.timezone: {value!r}") from exc
    return value


def _parse_cidr_list(value: object, key: str) -> tuple[IPNetwork, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"access.{key} must be a list of CIDR strings")
    networks: list[IPNetwork] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError(f"access.{key} entries must be non-empty CIDR strings")
        text = entry.strip()
        if "/" not in text:
            raise ConfigError(f"invalid CIDR in access.{key}: {entry!r}")
        try:
            networks.append(ipaddress.ip_network(text, strict=True))
        except ValueError as exc:
            raise ConfigError(f"invalid CIDR in access.{key}: {entry!r}") from exc
    return tuple(networks)


def load_config(path: str | Path) -> Config:
    config_path = Path(path)
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {config_path}: {exc.strerror or exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"config file {config_path} is not valid UTF-8") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc
    return parse_config(data)


def parse_config(data: dict[str, object]) -> Config:
    unknown = set(data) - _TOP_LEVEL_KEYS
    if unknown:
        raise ConfigError(f"unknown top-level config keys: {', '.join(sorted(unknown))}")
    if "server" not in data or not isinstance(data["server"], dict):
        raise ConfigError("missing [server] section")
    if "access" not in data or not isinstance(data["access"], dict):
        raise ConfigError("missing [access] section")
    server_raw = data["server"]
    access_raw = data["access"]
    assert isinstance(server_raw, dict)
    assert isinstance(access_raw, dict)

    unknown_server = set(server_raw) - _SERVER_KEYS
    if unknown_server:
        raise ConfigError(
            f"unknown [server] keys: {', '.join(sorted(str(k) for k in unknown_server))}"
        )
    missing_server = _SERVER_KEYS - set(server_raw)
    if missing_server:
        raise ConfigError(f"missing [server] keys: {', '.join(sorted(missing_server))}")

    unknown_access = set(access_raw) - _ACCESS_KEYS
    if unknown_access:
        raise ConfigError(
            f"unknown [access] keys: {', '.join(sorted(str(k) for k in unknown_access))}"
        )
    missing_access = _ACCESS_KEYS - set(access_raw)
    if missing_access:
        raise ConfigError(f"missing [access] keys: {', '.join(sorted(missing_access))}")

    listen = server_raw["listen"]
    host, port = parse_listen(listen)
    assert isinstance(listen, str)
    timezone = _parse_timezone(server_raw["timezone"])
    allow_cidrs = _parse_cidr_list(access_raw["allow_cidrs"], "allow_cidrs")
    trusted_proxies = _parse_cidr_list(access_raw["trusted_proxies"], "trusted_proxies")

    return Config(
        server=ServerConfig(
            listen=listen.strip(),
            listen_host=host,
            listen_port=port,
            timezone=timezone,
        ),
        access=AccessConfig(allow_cidrs=allow_cidrs, trusted_proxies=trusted_proxies),
    )
