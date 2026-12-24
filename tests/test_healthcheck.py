from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from conftest import make_config
from fastapi import FastAPI

from ogawa.app import create_app
from ogawa.healthcheck import (
    build_health_url,
    check_health,
    healthcheck_target,
    main,
)


@pytest.mark.parametrize(
    ("listen", "expected_host", "expected_port", "expected_url"),
    [
        ("0.0.0.0:8080", "127.0.0.1", 8080, "http://127.0.0.1:8080/healthz"),
        ("[::]:9000", "::1", 9000, "http://[::1]:9000/healthz"),
        ("192.0.2.10:18080", "192.0.2.10", 18080, "http://192.0.2.10:18080/healthz"),
        (
            "[2001:db8::10]:18080",
            "2001:db8::10",
            18080,
            "http://[2001:db8::10]:18080/healthz",
        ),
    ],
)
def test_healthcheck_target_follows_listen(
    listen: str,
    expected_host: str,
    expected_port: int,
    expected_url: str,
) -> None:
    cfg = make_config(listen=listen)
    assert healthcheck_target(cfg) == (expected_host, expected_port)
    assert build_health_url(cfg) == expected_url


@contextmanager
def _run_uvicorn(app: FastAPI, host: str) -> Iterator[int]:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    probe.bind((host, 0))
    port = int(probe.getsockname()[1])
    probe.close()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    try:
        while not server.started:
            if not thread.is_alive():
                raise RuntimeError("uvicorn exited during startup")
            if time.monotonic() > deadline:
                raise RuntimeError("uvicorn startup timed out")
            time.sleep(0.02)
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


@pytest.mark.parametrize("listen_host", ["0.0.0.0", "127.0.0.2"])
def test_check_health_follows_wildcard_and_specific_listen(
    tmp_path: Path, listen_host: str
) -> None:
    cfg = make_config(listen=f"{listen_host}:1")
    app = create_app(cfg, db_path=tmp_path / f"health-{listen_host}.db")
    with _run_uvicorn(app, listen_host) as port:
        live_cfg = make_config(listen=f"{listen_host}:{port}")
        assert check_health(live_cfg) is True


def test_healthcheck_cli_uses_config_and_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = make_config(listen="0.0.0.0:1")
    app = create_app(cfg, db_path=tmp_path / "cli-health.db")
    with _run_uvicorn(app, "0.0.0.0") as port:
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            f"""
[server]
listen = "0.0.0.0:{port}"
timezone = "Asia/Tokyo"

[access]
allow_cidrs = ["127.0.0.0/8", "::1/128"]
trusted_proxies = ["127.0.0.1/32", "::1/128"]
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("OGAWA_CONFIG", str(config_path))
        assert main() == 0
        assert capsys.readouterr().err == ""

    monkeypatch.setenv("OGAWA_CONFIG", str(tmp_path / "missing.toml"))
    assert main() == 1
    captured = capsys.readouterr()
    assert "configuration error" in captured.err
    assert "Traceback" not in captured.err
