from __future__ import annotations

from pathlib import Path

from ogawa.config import Config, parse_config


def make_config(
    *,
    allow_cidrs: list[str] | None = None,
    trusted_proxies: list[str] | None = None,
    listen: str = "127.0.0.1:8080",
    timezone: str = "Asia/Tokyo",
) -> Config:
    return parse_config(
        {
            "server": {"listen": listen, "timezone": timezone},
            "access": {
                "allow_cidrs": ["127.0.0.0/8", "::1/128"]
                if allow_cidrs is None
                else allow_cidrs,
                "trusted_proxies": ["127.0.0.1/32", "::1/128"]
                if trusted_proxies is None
                else trusted_proxies,
            },
        }
    )


def write_config(path: Path, *, allow_cidrs: list[str] | None = None) -> Path:
    allow = ["127.0.0.0/8", "::1/128"] if allow_cidrs is None else allow_cidrs
    allow_toml = ", ".join(f'"{item}"' for item in allow)
    path.write_text(
        f"""
[server]
listen = "127.0.0.1:8080"
timezone = "Asia/Tokyo"

[access]
allow_cidrs = [{allow_toml}]
trusted_proxies = ["127.0.0.1/32", "::1/128"]
""",
        encoding="utf-8",
    )
    return path
