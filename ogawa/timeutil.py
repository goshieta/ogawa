"""Server-side timezone display helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def parse_utc(timestamp: str) -> datetime:
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def to_timezone(timestamp: str, tz: str | ZoneInfo) -> datetime:
    zone = tz if isinstance(tz, ZoneInfo) else ZoneInfo(tz)
    return parse_utc(timestamp).astimezone(zone)


def format_local_time(
    timestamp: str,
    tz: str | ZoneInfo,
    fmt: str = "%Y-%m-%d %H:%M:%S %z",
) -> str:
    return to_timezone(timestamp, tz).strftime(fmt)
