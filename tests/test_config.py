from __future__ import annotations

from pathlib import Path

import pytest

from ogawa.config import load_config, parse_config
from ogawa.errors import ConfigError


def _valid_data() -> dict[str, object]:
    return {
        "server": {"listen": "127.0.0.1:8080", "timezone": "Asia/Tokyo"},
        "access": {
            "allow_cidrs": ["127.0.0.0/8", "::1/128"],
            "trusted_proxies": ["127.0.0.1/32", "::1/128"],
        },
    }


def test_load_config_valid(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[server]
listen = "[::1]:18080"
timezone = "UTC"

[access]
allow_cidrs = ["192.0.2.0/24", "2001:db8::/32"]
trusted_proxies = ["127.0.0.1/32"]
""",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.server.listen == "[::1]:18080"
    assert cfg.server.listen_host == "::1"
    assert cfg.server.listen_port == 18080
    assert cfg.server.timezone == "UTC"
    assert [str(n) for n in cfg.access.allow_cidrs] == ["192.0.2.0/24", "2001:db8::/32"]
    assert [str(n) for n in cfg.access.trusted_proxies] == ["127.0.0.1/32"]


def test_empty_allow_cidrs_is_accepted_for_fail_closed() -> None:
    data = _valid_data()
    assert isinstance(data["access"], dict)
    data["access"]["allow_cidrs"] = []
    cfg = parse_config(data)
    assert cfg.access.allow_cidrs == ()


def test_missing_file_fails(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.toml")


def test_malformed_toml_fails(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[server\nlisten = 'x'", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.pop("server"),
        lambda d: d.pop("access"),
        lambda d: d["server"].pop("listen"),
        lambda d: d["server"].pop("timezone"),
        lambda d: d["access"].pop("allow_cidrs"),
        lambda d: d["access"].pop("trusted_proxies"),
        lambda d: d["server"].__setitem__("extra", "x"),
        lambda d: d["access"].__setitem__("extra", "x"),
        lambda d: d.__setitem__("extra", {}),
    ],
)
def test_missing_or_unknown_keys_fail(mutator, tmp_path: Path) -> None:
    data = _valid_data()
    mutator(data)
    with pytest.raises(ConfigError):
        parse_config(data)


def test_load_config_file_unknown_key_fails(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
[server]
listen = "127.0.0.1:8080"
timezone = "UTC"
unknown = true

[access]
allow_cidrs = []
trusted_proxies = []
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize(
    "cidr",
    ["127.0.0.1/8", "not-a-cidr", "192.0.2.5", "2001:db8::/129", "", 123],
)
def test_invalid_cidr_fails(cidr) -> None:
    data = _valid_data()
    assert isinstance(data["access"], dict)
    data["access"]["allow_cidrs"] = [cidr]
    with pytest.raises(ConfigError):
        parse_config(data)


@pytest.mark.parametrize(
    "value",
    [
        "127.0.0.1",
        "127.0.0.1:",
        "127.0.0.1:0",
        "localhost:8080",
        "::1:8080",
        "[::1]:70000",
        "[bad]:80",
        8080,
    ],
)
def test_invalid_listen_fails(value) -> None:
    data = _valid_data()
    assert isinstance(data["server"], dict)
    data["server"]["listen"] = value
    with pytest.raises(ConfigError):
        parse_config(data)


@pytest.mark.parametrize("value", ["Not/AZone", "", 3])
def test_invalid_timezone_fails(value) -> None:
    data = _valid_data()
    assert isinstance(data["server"], dict)
    data["server"]["timezone"] = value
    with pytest.raises(ConfigError):
        parse_config(data)


@pytest.mark.parametrize("value", ["127.0.0.1/32", None, [1], 5])
def test_non_list_cidr_list_fails(value) -> None:
    data = _valid_data()
    assert isinstance(data["access"], dict)
    data["access"]["allow_cidrs"] = value
    with pytest.raises(ConfigError):
        parse_config(data)
