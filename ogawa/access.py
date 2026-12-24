"""Client IP resolution and CIDR access gate applied before routing."""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Sequence

from starlette.types import ASGIApp, Receive, Scope, Send

from .config import AccessConfig, IPAddress, IPNetwork

logger = logging.getLogger(__name__)


def normalize_ip(value: object) -> IPAddress | None:
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        address: IPAddress = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            return None
    else:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _ip_in_network(address: IPAddress, network: IPNetwork) -> bool:
    if address.version != network.version:
        return False
    return address in network


def is_allowed_ip(address: IPAddress | None, networks: Sequence[IPNetwork]) -> bool:
    if address is None:
        return False
    return any(_ip_in_network(address, network) for network in networks)


def is_trusted_proxy(address: IPAddress | None, networks: Sequence[IPNetwork]) -> bool:
    if address is None:
        return False
    return any(_ip_in_network(address, network) for network in networks)


def _header_values(headers: Sequence[tuple[bytes, bytes]], name: bytes) -> list[str]:
    values: list[str] = []
    for key, value in headers:
        if key.lower() == name:
            values.append(value.decode("latin-1"))
    return values


def resolve_client_ip(
    direct_peer: IPAddress | str | None,
    headers: Sequence[tuple[bytes, bytes]],
    trusted_proxies: Sequence[IPNetwork],
) -> IPAddress | None:
    direct = normalize_ip(direct_peer)
    if not is_trusted_proxy(direct, trusted_proxies):
        return direct

    raw_values = _header_values(headers, b"x-forwarded-for")
    if not raw_values:
        return direct

    tokens: list[str] = []
    for value in raw_values:
        for token in value.split(","):
            stripped = token.strip()
            if not stripped:
                return None
            tokens.append(stripped)
    if not tokens:
        return None

    parsed_tokens: list[IPAddress] = []
    for token in tokens:
        address = normalize_ip(token)
        if address is None:
            return None
        parsed_tokens.append(address)

    for address in reversed(parsed_tokens):
        if is_trusted_proxy(address, trusted_proxies):
            continue
        return address
    return parsed_tokens[0]


class AccessGate:
    """ASGI middleware enforcing the same CIDR decision for every application route."""

    def __init__(
        self,
        app: ASGIApp,
        config: AccessConfig,
        *,
        health_local_ips: Sequence[IPAddress | str] = (),
    ) -> None:
        self.app = app
        self.config = config
        local_ips: list[IPAddress] = []
        for value in health_local_ips:
            address = normalize_ip(value)
            if address is not None:
                local_ips.append(address)
        self.health_local_ips = tuple(local_ips)

    def _health_allowed(self, direct: IPAddress | None) -> bool:
        if direct is None:
            return False
        if direct.is_loopback:
            return True
        return any(direct == local for local in self.health_local_ips)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        direct_peer: object = None
        if isinstance(client, (tuple, list)) and client:
            direct_peer = client[0]
        direct = normalize_ip(direct_peer)
        path = scope.get("path", "")

        if path == "/healthz":
            allowed = self._health_allowed(direct)
            resolved = direct
        else:
            resolved = resolve_client_ip(
                direct, scope.get("headers", []), self.config.trusted_proxies
            )
            allowed = is_allowed_ip(resolved, self.config.allow_cidrs)

        if allowed:
            await self.app(scope, receive, send)
            return

        client_label = str(resolved) if resolved is not None else "unknown"
        logger.warning("access denied client=%s path=%s", client_label, path)
        body = b"Forbidden\n"
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
