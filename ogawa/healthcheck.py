"""Local /healthz probe used by the container healthcheck.

The target follows [server] listen in config.toml: wildcard listeners are probed
through loopback, while a specific listen IP is probed at that address with the
same IP as the source address so /healthz can stay local-only.
"""

from __future__ import annotations

import http.client
import os
import sys

from .config import Config, load_config
from .errors import ConfigError

DEFAULT_CONFIG_PATH = "/config/config.toml"
HEALTHCHECK_TIMEOUT = 3.0
_LOOPBACK_FOR_WILDCARD = {"0.0.0.0": "127.0.0.1", "::": "::1"}


def healthcheck_target(config: Config) -> tuple[str, int]:
    listen_host = config.server.listen_host
    target_host = _LOOPBACK_FOR_WILDCARD.get(listen_host, listen_host)
    return target_host, config.server.listen_port


def build_health_url(config: Config) -> str:
    target_host, target_port = healthcheck_target(config)
    if ":" in target_host:
        formatted_host = f"[{target_host}]"
    else:
        formatted_host = target_host
    return f"http://{formatted_host}:{target_port}/healthz"


def _source_address(config: Config) -> tuple[str, int] | None:
    listen_host = config.server.listen_host
    if listen_host in _LOOPBACK_FOR_WILDCARD:
        return None
    return (listen_host, 0)


def check_health(config: Config, timeout: float = HEALTHCHECK_TIMEOUT) -> bool:
    target_host, target_port = healthcheck_target(config)
    connection = http.client.HTTPConnection(
        target_host,
        target_port,
        timeout=timeout,
        source_address=_source_address(config),
    )
    try:
        connection.request("GET", "/healthz", headers={"Connection": "close"})
        response = connection.getresponse()
        response.read(4096)
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def main() -> int:
    config_path = os.environ.get("OGAWA_CONFIG", DEFAULT_CONFIG_PATH)
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"healthcheck: configuration error: {exc}", file=sys.stderr)
        return 1
    if check_health(config):
        return 0
    print("healthcheck: /healthz request failed", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
