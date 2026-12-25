from __future__ import annotations

import logging
from pathlib import Path

import pytest
from conftest import make_config
from fastapi.testclient import TestClient

from ogawa.app import create_app
from ogawa.errors import ConfigError


def test_root_and_mcp_have_same_access_decision(tmp_path: Path) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"])
    app = create_app(cfg, db_path=tmp_path / "ogawa.db")

    @app.get("/")
    def index() -> dict[str, str]:
        return {"route": "index"}

    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }

    with TestClient(app, client=("198.51.100.50", 40000)) as client:
        root = client.get("/")
        mcp_resp = client.post("/mcp", json=initialize)
        assert root.status_code == 403
        assert mcp_resp.status_code == 403
        assert root.text == mcp_resp.text
        assert "192.0.2.0/24" not in root.text
        assert "allow_cidrs" not in root.text

    with TestClient(app, client=("192.0.2.50", 40000)) as client:
        assert client.get("/").status_code == 200
        response = client.post(
            "/mcp", json=initialize, headers={"Accept": "application/json"}
        )
        assert response.status_code == 200
        assert response.json()["result"]["serverInfo"]["name"] == "ogawa"


def test_app_title_and_lifespan_wiring(tmp_path: Path) -> None:
    cfg = make_config()
    app = create_app(cfg, db_path=tmp_path / "ogawa.db")
    assert app.title == "ogawa"
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        assert client.app.state.config is cfg
        service = client.app.state.board_service
        created = service.create_thread("title", "body")
        assert service.get_thread(created.thread_id).thread.title == "title"
        assert client.get("/healthz").status_code == 200


def test_healthz_loopback_only_and_db_check(tmp_path: Path) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"])
    app = create_app(cfg, db_path=tmp_path / "ogawa.db")
    with TestClient(app, client=("192.0.2.10", 1)) as client:
        assert client.get("/healthz").status_code == 403
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    with TestClient(app, client=("::ffff:127.0.0.1", 1)) as client:
        assert client.get("/healthz").status_code == 200
    with TestClient(app, client=("::1", 1)) as client:
        assert client.get("/healthz").status_code == 200


def test_healthz_returns_503_when_database_unavailable(tmp_path: Path) -> None:
    cfg = make_config()
    app = create_app(cfg, db_path=tmp_path / "ogawa.db")
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        app.state.db_path = tmp_path / "missing-dir" / "nested" / "ogawa.db"
        response = client.get("/healthz")
        assert response.status_code == 503
        assert response.json() == {"status": "error"}


def test_empty_allow_list_logs_fail_closed(tmp_path: Path, caplog) -> None:
    cfg = make_config(allow_cidrs=[])
    app = create_app(cfg, db_path=tmp_path / "ogawa.db")
    with caplog.at_level(logging.WARNING):
        with TestClient(app, client=("127.0.0.1", 1)) as client:
            assert client.get("/healthz").status_code == 200
            assert client.get("/anything").status_code == 403
    assert any("fail-closed" in record.getMessage() for record in caplog.records)


def test_healthz_allows_specific_listen_ip_only_from_that_local_address(
    tmp_path: Path,
) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"], listen="198.51.100.10:8080")
    app = create_app(cfg, db_path=tmp_path / "specific-health.db")
    with TestClient(app, client=("198.51.100.10", 1)) as local:
        assert local.get("/healthz").status_code == 200
        assert local.get("/").status_code == 403
    with TestClient(app, client=("192.0.2.10", 1)) as allowed_client:
        assert allowed_client.get("/").status_code == 200
        assert allowed_client.get("/healthz").status_code == 403
        spoofed = allowed_client.get(
            "/healthz", headers={"X-Forwarded-For": "198.51.100.10"}
        )
        assert spoofed.status_code == 403


def test_healthz_wildcard_listen_does_not_allow_remote_clients(tmp_path: Path) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"], listen="0.0.0.0:8080")
    app = create_app(cfg, db_path=tmp_path / "wildcard-health.db")
    with TestClient(app, client=("192.0.2.10", 1)) as remote:
        assert remote.get("/").status_code == 200
        assert remote.get("/healthz").status_code == 403
        spoofed = remote.get("/healthz", headers={"X-Forwarded-For": "127.0.0.1"})
        assert spoofed.status_code == 403
    with TestClient(app, client=("127.0.0.1", 1)) as local:
        assert local.get("/healthz").status_code == 200


def test_create_app_loads_config_file_and_fails_fast(tmp_path: Path, caplog) -> None:
    with pytest.raises(ConfigError):
        create_app(config_path=tmp_path / "missing.toml", db_path=tmp_path / "ogawa.db")
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[server]
listen = "127.0.0.1:8080"
timezone = "UTC"
[access]
allow_cidrs = ["192.0.2.0/24"]
trusted_proxies = ["127.0.0.1/32"]
""",
        encoding="utf-8",
    )
    app = create_app(config_path=config_path, db_path=tmp_path / "ogawa.db")
    assert app.state.config.server.listen_port == 8080
