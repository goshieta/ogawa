from __future__ import annotations

import ipaddress
import logging

from conftest import make_config
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ogawa.access import AccessGate, is_allowed_ip, normalize_ip, resolve_client_ip
from ogawa.config import AccessConfig


def _networks(*values: str):
    return tuple(ipaddress.ip_network(value, strict=True) for value in values)


def test_normalize_ipv4_mapped_and_invalid() -> None:
    mapped = normalize_ip("::ffff:192.0.2.10")
    assert str(mapped) == "192.0.2.10"
    assert str(normalize_ip(" 2001:db8::1 ")) == "2001:db8::1"
    assert normalize_ip("not-an-ip") is None
    assert normalize_ip(None) is None
    assert normalize_ip(123) is None


def test_cidr_boundaries_ipv4_and_ipv6() -> None:
    nets = _networks("192.0.2.0/24", "2001:db8::/32")
    assert is_allowed_ip(ipaddress.ip_address("192.0.2.0"), nets)
    assert is_allowed_ip(ipaddress.ip_address("192.0.2.255"), nets)
    assert not is_allowed_ip(ipaddress.ip_address("192.0.1.255"), nets)
    assert not is_allowed_ip(ipaddress.ip_address("192.0.3.0"), nets)
    assert is_allowed_ip(ipaddress.ip_address("2001:db8::"), nets)
    assert is_allowed_ip(ipaddress.ip_address("2001:db8:ffff:ffff:ffff:ffff:ffff:ffff"), nets)
    assert not is_allowed_ip(ipaddress.ip_address("2001:db9::"), nets)


def test_ipv4_mapped_ipv6_matches_ipv4_cidr() -> None:
    nets = _networks("192.0.2.0/24")
    assert is_allowed_ip(normalize_ip("::ffff:192.0.2.7"), nets)
    assert not is_allowed_ip(normalize_ip("::ffff:198.51.100.7"), nets)


def test_empty_allow_list_denies_everyone() -> None:
    assert not is_allowed_ip(ipaddress.ip_address("127.0.0.1"), ())
    assert not is_allowed_ip(None, _networks("127.0.0.0/8"))


def test_trusted_proxy_xff_resolution_right_to_left() -> None:
    trusted = _networks("127.0.0.1/32")
    headers = [(b"x-forwarded-for", b"192.0.2.10, 127.0.0.1")]
    resolved = resolve_client_ip("127.0.0.1", headers, trusted)
    assert str(resolved) == "192.0.2.10"

    spoofed = [(b"x-forwarded-for", b"192.0.2.10, 198.51.100.20")]
    resolved = resolve_client_ip("127.0.0.1", spoofed, trusted)
    assert str(resolved) == "198.51.100.20"

    multiple_headers = [
        (b"x-forwarded-for", b"192.0.2.10"),
        (b"x-forwarded-for", b"127.0.0.1"),
    ]
    resolved = resolve_client_ip("127.0.0.1", multiple_headers, trusted)
    assert str(resolved) == "192.0.2.10"


def test_trusted_proxy_mapped_and_malformed_xff() -> None:
    trusted = _networks("127.0.0.1/32", "::1/128")
    mapped = [(b"x-forwarded-for", b"::ffff:192.0.2.10")]
    assert str(resolve_client_ip("127.0.0.1", mapped, trusted)) == "192.0.2.10"

    malformed = [(b"x-forwarded-for", b"192.0.2.10, garbage")]
    assert resolve_client_ip("127.0.0.1", malformed, trusted) is None

    empty = [(b"x-forwarded-for", b"")]
    assert resolve_client_ip("127.0.0.1", empty, trusted) is None

    all_trusted = [(b"x-forwarded-for", b"127.0.0.1")]
    assert str(resolve_client_ip("127.0.0.1", all_trusted, trusted)) == "127.0.0.1"


def test_untrusted_peer_xff_is_ignored() -> None:
    trusted = _networks("127.0.0.1/32")
    headers = [(b"x-forwarded-for", b"192.0.2.10")]
    assert str(resolve_client_ip("198.51.100.5", headers, trusted)) == "198.51.100.5"
    assert resolve_client_ip("garbage", headers, trusted) is None


def test_xff_chain_through_multiple_trusted_proxies() -> None:
    trusted = _networks("127.0.0.1/32", "192.0.2.0/24")
    headers = [(b"x-forwarded-for", b"198.51.100.9, 192.0.2.7, 127.0.0.1")]
    resolved = resolve_client_ip("127.0.0.1", headers, trusted)
    assert str(resolved) == "198.51.100.9"


def _gate_app(allow_cidrs: list[str], trusted_proxies: list[str] | None = None) -> FastAPI:
    cfg = make_config(allow_cidrs=allow_cidrs, trusted_proxies=trusted_proxies)
    app = FastAPI()
    app.add_middleware(AccessGate, config=cfg.access)

    @app.get("/")
    def index() -> dict[str, str]:
        return {"route": "index"}

    @app.post("/mcp")
    def mcp() -> dict[str, str]:
        return {"route": "mcp"}

    @app.get("/assets/app.css")
    def asset() -> dict[str, str]:
        return {"route": "asset"}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def test_root_and_mcp_have_same_access_decision() -> None:
    app = _gate_app(["192.0.2.0/24"])
    with TestClient(app, client=("198.51.100.50", 40000)) as client:
        root = client.get("/")
        mcp_resp = client.post("/mcp")
        assert root.status_code == 403
        assert mcp_resp.status_code == 403
        assert root.text == mcp_resp.text
        assert "192.0.2.0/24" not in root.text
        assert "allow_cidrs" not in root.text

    with TestClient(app, client=("192.0.2.50", 40000)) as client:
        assert client.get("/").status_code == 200
        assert client.post("/mcp").status_code == 200


def test_static_and_form_routes_gated_identically() -> None:
    app = _gate_app(["192.0.2.0/24"])
    with TestClient(app, client=("198.51.100.1", 1)) as client:
        assert client.get("/assets/app.css").status_code == 403
    with TestClient(app, client=("192.0.2.1", 1)) as client:
        assert client.get("/assets/app.css").status_code == 200


def test_access_via_trusted_proxy_xff() -> None:
    app = _gate_app(["192.0.2.0/24"])
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        denied = client.get("/", headers={"X-Forwarded-For": "198.51.100.9"})
        assert denied.status_code == 403
        allowed = client.get("/", headers={"X-Forwarded-For": "192.0.2.9, 127.0.0.1"})
        assert allowed.status_code == 200


def test_untrusted_direct_peer_cannot_spoof_xff() -> None:
    app = _gate_app(["192.0.2.0/24"])
    with TestClient(app, client=("198.51.100.9", 1)) as client:
        response = client.get("/", headers={"X-Forwarded-For": "192.0.2.9"})
        assert response.status_code == 403


def test_healthz_gate_loopback_only_and_ignores_xff() -> None:
    app = _gate_app(["192.0.2.0/24"])
    with TestClient(app, client=("192.0.2.10", 1)) as client:
        assert client.get("/healthz").status_code == 403
        response = client.get("/healthz", headers={"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 403
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        assert client.get("/healthz").status_code == 200
        response = client.get("/healthz", headers={"X-Forwarded-For": "198.51.100.1"})
        assert response.status_code == 200
    with TestClient(app, client=("::ffff:127.0.0.1", 1)) as client:
        assert client.get("/healthz").status_code == 200
    with TestClient(app, client=("::1", 1)) as client:
        assert client.get("/healthz").status_code == 200


def test_denied_log_contains_ip_and_path_only(caplog) -> None:
    cfg = AccessConfig(
        allow_cidrs=_networks("192.0.2.0/24"),
        trusted_proxies=_networks("127.0.0.1/32"),
    )
    gate_test_app = FastAPI()
    gate_test_app.add_middleware(AccessGate, config=cfg)
    with caplog.at_level(logging.WARNING):
        with TestClient(gate_test_app, client=("198.51.100.7", 1)) as client:
            response = client.get("/secret-path?token=abc", headers={"X-Forwarded-For": "1.2.3.4"})
            assert response.status_code == 403
    message = " ".join(record.getMessage() for record in caplog.records)
    assert "198.51.100.7" in message
    assert "/secret-path" in message
    assert "1.2.3.4" not in message
    assert "token=abc" not in message
    assert "192.0.2.0/24" not in message
