"""SQLite schema, migrations, and connection helpers."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .errors import StorageError

LATEST_SCHEMA_VERSION = 1

MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE threads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL REFERENCES channels(id),
            author TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            idempotency_key TEXT,
            created_at TEXT NOT NULL,
            last_activity_at TEXT NOT NULL,
            reply_count INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id INTEGER NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            idempotency_key TEXT,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        )
        """,
        """
        CREATE TABLE thread_tags (
            thread_id INTEGER NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
            PRIMARY KEY (thread_id, tag_id)
        )
        """,
        """
        CREATE UNIQUE INDEX idx_threads_idempotency_key
            ON threads(idempotency_key) WHERE idempotency_key IS NOT NULL
        """,
        """
        CREATE UNIQUE INDEX idx_replies_idempotency_key
            ON replies(idempotency_key) WHERE idempotency_key IS NOT NULL
        """,
        """
        CREATE INDEX idx_threads_activity
            ON threads(last_activity_at DESC, id DESC)
        """,
        """
        CREATE INDEX idx_threads_channel_activity
            ON threads(channel_id, last_activity_at DESC, id DESC)
        """,
        """
        CREATE INDEX idx_replies_thread_id
            ON replies(thread_id, id)
        """,
        """
        CREATE INDEX idx_thread_tags_tag_thread
            ON thread_tags(tag_id, thread_id)
        """,
    ),
}


def utc_now_iso(moment: datetime | None = None) -> str:
    now = moment if moment is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def connect(db_path: str | Path) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(
            str(db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=True,
        )
    except sqlite3.Error as exc:
        raise StorageError("cannot open database") from exc
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error as exc:
        conn.close()
        raise StorageError("cannot configure database connection") from exc
    return conn


@contextmanager
def open_connection(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise StorageError("database is busy; retry the request") from exc
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def init_db(db_path: str | Path) -> None:
    path = Path(db_path)
    try:
        if path.parent and str(path.parent) not in ("", "."):
            path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StorageError("cannot create database directory") from exc

    conn = connect(path)
    try:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            with write_transaction(conn):
                current = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if current > LATEST_SCHEMA_VERSION:
                    raise StorageError(
                        "database schema is newer than this application version"
                    )
                for version in range(current + 1, LATEST_SCHEMA_VERSION + 1):
                    for statement in MIGRATIONS[version]:
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {version}")
                conn.execute(
                    "INSERT OR IGNORE INTO channels(slug, created_at) VALUES (?, ?)",
                    ("general", utc_now_iso()),
                )
        except sqlite3.Error as exc:
            raise StorageError("database initialization failed") from exc
    finally:
        conn.close()


def check_db(db_path: str | Path) -> bool:
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT 1").fetchone()
        return row is not None and row[0] == 1
    except sqlite3.Error as exc:
        raise StorageError("database check failed") from exc
    finally:
        conn.close()
