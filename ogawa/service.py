"""Synchronous BoardService shared by the future Web UI and MCP layers."""

from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from .db import init_db, open_connection, utc_now_iso, write_transaction
from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .models import (
    ChannelInfo,
    Reply,
    ReplyCreateResult,
    SearchResult,
    TagInfo,
    ThreadCreateResult,
    ThreadDetail,
    ThreadPage,
    ThreadSummary,
    ThreadWithReplies,
)

ANONYMOUS_AUTHOR = "anonymous"
DEFAULT_CHANNEL = "general"

MAX_AUTHOR_LENGTH = 48
MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 65536
MAX_TAGS = 10
MAX_TAG_LENGTH = 32
MAX_IDEMPOTENCY_KEY_LENGTH = 128
MAX_QUERY_LENGTH = 1000
PREVIEW_LENGTH = 280

LIST_LIMIT_DEFAULT = 20
LIST_LIMIT_MAX = 100
REPLY_LIMIT_DEFAULT = 100
REPLY_LIMIT_MAX = 200
SEARCH_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 50

_CHANNEL_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def normalize_author(author: str | None) -> str:
    if author is None:
        return ANONYMOUS_AUTHOR
    if not isinstance(author, str):
        raise ValidationError("author must be a string")
    value = author.strip()
    if value == "":
        return ANONYMOUS_AUTHOR
    if len(value) > MAX_AUTHOR_LENGTH:
        raise ValidationError(f"author must be at most {MAX_AUTHOR_LENGTH} characters")
    for char in value:
        if unicodedata.category(char) == "Cc":
            raise ValidationError("author must not contain control characters")
    return value


def normalize_channel(channel: str | None) -> str:
    if channel is None:
        return DEFAULT_CHANNEL
    if not isinstance(channel, str):
        raise ValidationError("channel must be a string")
    value = channel.strip().lower()
    if value == "":
        return DEFAULT_CHANNEL
    if _CHANNEL_RE.fullmatch(value) is None:
        raise ValidationError(
            "channel must be 1-32 characters of [a-z0-9][a-z0-9_-] after lowercasing"
        )
    return value


def normalize_title(title: str) -> str:
    if not isinstance(title, str):
        raise ValidationError("title must be a string")
    value = title.strip()
    if not 1 <= len(value) <= MAX_TITLE_LENGTH:
        raise ValidationError(f"title must be 1-{MAX_TITLE_LENGTH} characters")
    return value


def normalize_body(body: str) -> str:
    if not isinstance(body, str):
        raise ValidationError("body must be a string")
    value = body.strip()
    if not 1 <= len(value) <= MAX_BODY_LENGTH:
        raise ValidationError(f"body must be 1-{MAX_BODY_LENGTH} characters")
    return value


def normalize_tag(tag: str) -> str:
    if not isinstance(tag, str):
        raise ValidationError("tag must be a string")
    value = unicodedata.normalize("NFKC", tag).strip()
    if value.startswith("#"):
        value = value[1:]
    value = value.casefold()
    if not 1 <= len(value) <= MAX_TAG_LENGTH:
        raise ValidationError(f"tag must be 1-{MAX_TAG_LENGTH} characters")
    for char in value:
        if char.isspace() or char == "," or unicodedata.category(char) == "Cc":
            raise ValidationError("tag must not contain whitespace, commas, or control characters")
    return value


def normalize_tags(tags: Sequence[str] | None) -> tuple[str, ...]:
    if tags is None:
        return ()
    if isinstance(tags, (str, bytes)) or not isinstance(tags, Sequence):
        raise ValidationError("tags must be a list of strings")
    if len(tags) > MAX_TAGS:
        raise ValidationError(f"at most {MAX_TAGS} tags are allowed")
    normalized = {normalize_tag(tag) for tag in tags}
    return tuple(sorted(normalized))


def normalize_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    if not isinstance(key, str):
        raise ValidationError("idempotency_key must be a string")
    if not 1 <= len(key) <= MAX_IDEMPOTENCY_KEY_LENGTH:
        raise ValidationError(
            f"idempotency_key must be 1-{MAX_IDEMPOTENCY_KEY_LENGTH} characters"
        )
    return key


def _validate_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{name} must be a positive integer")
    return value


def _validate_limit(limit: object, maximum: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValidationError("limit must be an integer")
    if not 1 <= limit <= maximum:
        raise ValidationError(f"limit must be between 1 and {maximum}")
    return limit


def _normalize_optional_channel_filter(channel: str | None) -> str | None:
    if channel is None:
        return None
    if not isinstance(channel, str):
        raise ValidationError("channel filter must be a string")
    if channel.strip() == "":
        return None
    return normalize_channel(channel)


def _normalize_optional_tag_filter(tag: str | None) -> str | None:
    if tag is None:
        return None
    if not isinstance(tag, str):
        raise ValidationError("tag filter must be a string")
    if tag.strip() == "":
        return None
    return normalize_tag(tag)


def _encode_cursor(last_activity_at: str, thread_id: int) -> str:
    payload = json.dumps(
        ["v1", last_activity_at, thread_id], separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: object) -> tuple[str, int]:
    if not isinstance(cursor, str) or not cursor:
        raise ValidationError("invalid cursor")
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(cursor + padding)
        data = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValidationError("invalid cursor") from exc
    if not isinstance(data, list) or len(data) != 3 or data[0] != "v1":
        raise ValidationError("invalid cursor")
    timestamp, thread_id = data[1], data[2]
    if not isinstance(timestamp, str) or _TIMESTAMP_RE.fullmatch(timestamp) is None:
        raise ValidationError("invalid cursor")
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id < 1:
        raise ValidationError("invalid cursor")
    return timestamp, thread_id


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _make_preview(body: str) -> str:
    return body[:PREVIEW_LENGTH]


def _make_excerpt(text: str, query: str) -> str:
    if len(text) <= PREVIEW_LENGTH:
        return text
    index = text.find(query)
    if index == -1:
        index = text.casefold().find(query.casefold())
    if index == -1:
        return text[:PREVIEW_LENGTH]
    context = max(0, PREVIEW_LENGTH - len(query))
    start = max(0, index - context // 2)
    end = min(len(text), start + PREVIEW_LENGTH)
    if end - start < PREVIEW_LENGTH:
        start = max(0, end - PREVIEW_LENGTH)
    return text[start:end]


def _tags_for_threads(
    conn: sqlite3.Connection, thread_ids: Sequence[int]
) -> dict[int, tuple[str, ...]]:
    if not thread_ids:
        return {}
    placeholders = ",".join("?" for _ in thread_ids)
    rows = conn.execute(
        f"""
        SELECT tt.thread_id, tg.name
        FROM thread_tags tt
        JOIN tags tg ON tg.id = tt.tag_id
        WHERE tt.thread_id IN ({placeholders})
        ORDER BY tg.name ASC
        """,
        tuple(thread_ids),
    ).fetchall()
    grouped: dict[int, list[str]] = {}
    for row in rows:
        grouped.setdefault(int(row["thread_id"]), []).append(str(row["name"]))
    return {thread_id: tuple(names) for thread_id, names in grouped.items()}


class BoardService:
    def __init__(
        self, db_path: str | Path, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.db_path = Path(db_path)
        self._clock = clock
        init_db(db_path)

    def _now(self) -> str:
        if self._clock is None:
            return utc_now_iso()
        return utc_now_iso(self._clock())

    def channels(self) -> tuple[ChannelInfo, ...]:
        try:
            with open_connection(self.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT c.slug,
                           COUNT(t.id) AS thread_count,
                           MAX(t.last_activity_at) AS last_activity_at
                    FROM channels c
                    LEFT JOIN threads t ON t.channel_id = c.id
                    GROUP BY c.id, c.slug
                    ORDER BY c.slug ASC
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError("cannot load channels") from exc
        return tuple(
            ChannelInfo(
                slug=str(row["slug"]),
                thread_count=int(row["thread_count"]),
                last_activity_at=row["last_activity_at"],
            )
            for row in rows
        )

    def tags(self) -> tuple[TagInfo, ...]:
        try:
            with open_connection(self.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT tg.name,
                           COUNT(tt.thread_id) AS thread_count,
                           MAX(t.last_activity_at) AS last_activity_at
                    FROM tags tg
                    JOIN thread_tags tt ON tt.tag_id = tg.id
                    JOIN threads t ON t.id = tt.thread_id
                    GROUP BY tg.id, tg.name
                    ORDER BY thread_count DESC, tg.name ASC
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError("cannot load tags") from exc
        return tuple(
            TagInfo(
                name=str(row["name"]),
                thread_count=int(row["thread_count"]),
                last_activity_at=row["last_activity_at"],
            )
            for row in rows
        )

    def create_thread(
        self,
        title: str,
        body: str,
        author: str | None = None,
        channel: str | None = None,
        tags: Sequence[str] | None = None,
        idempotency_key: str | None = None,
    ) -> ThreadCreateResult:
        norm_title = normalize_title(title)
        norm_body = normalize_body(body)
        norm_author = normalize_author(author)
        norm_channel = normalize_channel(channel)
        norm_tags = normalize_tags(tags)
        norm_key = normalize_idempotency_key(idempotency_key)

        try:
            with open_connection(self.db_path) as conn:
                with write_transaction(conn):
                    if norm_key is not None:
                        existing = conn.execute(
                            """
                            SELECT t.id, t.author, t.title, t.body, t.created_at,
                                   c.slug AS channel
                            FROM threads t
                            JOIN channels c ON c.id = t.channel_id
                            WHERE t.idempotency_key = ?
                            """,
                            (norm_key,),
                        ).fetchone()
                        if existing is not None:
                            existing_tags = _tags_for_threads(
                                conn, [int(existing["id"])]
                            ).get(int(existing["id"]), ())
                            same_payload = (
                                existing["author"] == norm_author
                                and existing["title"] == norm_title
                                and existing["body"] == norm_body
                                and existing["channel"] == norm_channel
                                and existing_tags == norm_tags
                            )
                            if not same_payload:
                                raise ConflictError(
                                    "idempotency key was already used with a different payload"
                                )
                            return ThreadCreateResult(
                                thread_id=int(existing["id"]),
                                channel=str(existing["channel"]),
                                author=str(existing["author"]),
                                tags=existing_tags,
                                created_at=str(existing["created_at"]),
                                duplicate=True,
                            )

                    now = self._now()
                    channel_row = conn.execute(
                        "SELECT id FROM channels WHERE slug = ?", (norm_channel,)
                    ).fetchone()
                    if channel_row is None:
                        cursor = conn.execute(
                            "INSERT INTO channels(slug, created_at) VALUES (?, ?)",
                            (norm_channel, now),
                        )
                        channel_id = int(cursor.lastrowid)
                    else:
                        channel_id = int(channel_row["id"])

                    tag_ids: list[int] = []
                    for tag_name in norm_tags:
                        tag_row = conn.execute(
                            "SELECT id FROM tags WHERE name = ?", (tag_name,)
                        ).fetchone()
                        if tag_row is None:
                            cursor = conn.execute(
                                "INSERT INTO tags(name) VALUES (?)", (tag_name,)
                            )
                            tag_ids.append(int(cursor.lastrowid))
                        else:
                            tag_ids.append(int(tag_row["id"]))

                    cursor = conn.execute(
                        """
                        INSERT INTO threads(
                            channel_id, author, title, body, idempotency_key,
                            created_at, last_activity_at, reply_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            channel_id,
                            norm_author,
                            norm_title,
                            norm_body,
                            norm_key,
                            now,
                            now,
                        ),
                    )
                    thread_id = int(cursor.lastrowid)
                    for tag_id in tag_ids:
                        conn.execute(
                            "INSERT INTO thread_tags(thread_id, tag_id) VALUES (?, ?)",
                            (thread_id, tag_id),
                        )
                    return ThreadCreateResult(
                        thread_id=thread_id,
                        channel=norm_channel,
                        author=norm_author,
                        tags=norm_tags,
                        created_at=now,
                        duplicate=False,
                    )
        except (ConflictError, ValidationError):
            raise
        except sqlite3.Error as exc:
            raise StorageError("cannot create thread; retry the request") from exc

    def create_reply(
        self,
        thread_id: int,
        body: str,
        author: str | None = None,
        idempotency_key: str | None = None,
    ) -> ReplyCreateResult:
        parent_id = _validate_positive_int(thread_id, "thread_id")
        norm_body = normalize_body(body)
        norm_author = normalize_author(author)
        norm_key = normalize_idempotency_key(idempotency_key)

        try:
            with open_connection(self.db_path) as conn:
                with write_transaction(conn):
                    if norm_key is not None:
                        existing = conn.execute(
                            """
                            SELECT id, thread_id, author, body, created_at
                            FROM replies
                            WHERE idempotency_key = ?
                            """,
                            (norm_key,),
                        ).fetchone()
                        if existing is not None:
                            same_payload = (
                                int(existing["thread_id"]) == parent_id
                                and existing["author"] == norm_author
                                and existing["body"] == norm_body
                            )
                            if not same_payload:
                                raise ConflictError(
                                    "idempotency key was already used with a different payload"
                                )
                            return ReplyCreateResult(
                                reply_id=int(existing["id"]),
                                thread_id=int(existing["thread_id"]),
                                author=str(existing["author"]),
                                created_at=str(existing["created_at"]),
                                duplicate=True,
                            )

                    parent = conn.execute(
                        "SELECT id FROM threads WHERE id = ?", (parent_id,)
                    ).fetchone()
                    if parent is None:
                        raise NotFoundError(f"thread {parent_id} not found")

                    now = self._now()
                    cursor = conn.execute(
                        """
                        INSERT INTO replies(thread_id, author, body, idempotency_key, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (parent_id, norm_author, norm_body, norm_key, now),
                    )
                    reply_id = int(cursor.lastrowid)
                    conn.execute(
                        """
                        UPDATE threads
                        SET reply_count = reply_count + 1,
                            last_activity_at = ?
                        WHERE id = ?
                        """,
                        (now, parent_id),
                    )
                    return ReplyCreateResult(
                        reply_id=reply_id,
                        thread_id=parent_id,
                        author=norm_author,
                        created_at=now,
                        duplicate=False,
                    )
        except (ConflictError, NotFoundError, ValidationError):
            raise
        except sqlite3.Error as exc:
            raise StorageError("cannot create reply; retry the request") from exc

    def list_threads(
        self,
        limit: int = LIST_LIMIT_DEFAULT,
        before: str | None = None,
        channel: str | None = None,
        tag: str | None = None,
    ) -> ThreadPage:
        norm_limit = _validate_limit(limit, LIST_LIMIT_MAX)
        cursor = _decode_cursor(before) if before is not None else None
        channel_filter = _normalize_optional_channel_filter(channel)
        tag_filter = _normalize_optional_tag_filter(tag)

        where: list[str] = []
        params: list[object] = []
        if channel_filter is not None:
            where.append("c.slug = ?")
            params.append(channel_filter)
        if tag_filter is not None:
            where.append(
                """
                EXISTS (
                    SELECT 1 FROM thread_tags tt
                    JOIN tags tg ON tg.id = tt.tag_id
                    WHERE tt.thread_id = t.id AND tg.name = ?
                )
                """
            )
            params.append(tag_filter)
        if cursor is not None:
            where.append("(t.last_activity_at < ? OR (t.last_activity_at = ? AND t.id < ?))")
            params.extend([cursor[0], cursor[0], cursor[1]])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        params.append(norm_limit + 1)

        try:
            with open_connection(self.db_path) as conn:
                rows = conn.execute(
                    f"""
                    SELECT t.id, t.author, t.title, t.body, t.created_at,
                           t.last_activity_at, t.reply_count, c.slug AS channel
                    FROM threads t
                    JOIN channels c ON c.id = t.channel_id
                    {where_sql}
                    ORDER BY t.last_activity_at DESC, t.id DESC
                    LIMIT ?
                    """,
                    tuple(params),
                ).fetchall()
                has_more = len(rows) > norm_limit
                page_rows = rows[:norm_limit]
                thread_ids = [int(row["id"]) for row in page_rows]
                tags_map = _tags_for_threads(conn, thread_ids)
        except sqlite3.Error as exc:
            raise StorageError("cannot list threads") from exc

        items = tuple(
            ThreadSummary(
                id=int(row["id"]),
                channel=str(row["channel"]),
                author=str(row["author"]),
                title=str(row["title"]),
                preview=_make_preview(str(row["body"])),
                tags=tags_map.get(int(row["id"]), ()),
                created_at=str(row["created_at"]),
                last_activity_at=str(row["last_activity_at"]),
                reply_count=int(row["reply_count"]),
            )
            for row in page_rows
        )
        next_before = None
        if has_more and items:
            last = items[-1]
            next_before = _encode_cursor(last.last_activity_at, last.id)
        return ThreadPage(items=items, next_before=next_before)

    def get_thread(
        self,
        thread_id: int,
        after_reply_id: int | None = None,
        limit: int = REPLY_LIMIT_DEFAULT,
    ) -> ThreadWithReplies:
        tid = _validate_positive_int(thread_id, "thread_id")
        after = (
            None
            if after_reply_id is None
            else _validate_positive_int(after_reply_id, "after_reply_id")
        )
        norm_limit = _validate_limit(limit, REPLY_LIMIT_MAX)

        try:
            with open_connection(self.db_path) as conn:
                conn.execute("BEGIN")
                try:
                    thread_row = conn.execute(
                        """
                        SELECT t.id, t.author, t.title, t.body, t.created_at,
                               t.last_activity_at, t.reply_count, c.slug AS channel
                        FROM threads t
                        JOIN channels c ON c.id = t.channel_id
                        WHERE t.id = ?
                        """,
                        (tid,),
                    ).fetchone()
                    if thread_row is None:
                        raise NotFoundError(f"thread {tid} not found")
                    tags_map = _tags_for_threads(conn, [tid])
                    reply_params: list[object] = [tid]
                    reply_where = "WHERE thread_id = ?"
                    if after is not None:
                        reply_where += " AND id > ?"
                        reply_params.append(after)
                    reply_params.append(norm_limit + 1)
                    reply_rows = conn.execute(
                        f"""
                        SELECT id, thread_id, author, body, created_at
                        FROM replies
                        {reply_where}
                        ORDER BY id ASC
                        LIMIT ?
                        """,
                        tuple(reply_params),
                    ).fetchall()
                finally:
                    conn.execute("COMMIT")
        except (NotFoundError, ValidationError):
            raise
        except sqlite3.Error as exc:
            raise StorageError("cannot load thread") from exc

        has_more = len(reply_rows) > norm_limit
        page_rows = reply_rows[:norm_limit]
        detail = ThreadDetail(
            id=int(thread_row["id"]),
            channel=str(thread_row["channel"]),
            author=str(thread_row["author"]),
            title=str(thread_row["title"]),
            body=str(thread_row["body"]),
            tags=tags_map.get(tid, ()),
            created_at=str(thread_row["created_at"]),
            last_activity_at=str(thread_row["last_activity_at"]),
            reply_count=int(thread_row["reply_count"]),
        )
        replies = tuple(
            Reply(
                id=int(row["id"]),
                thread_id=int(row["thread_id"]),
                author=str(row["author"]),
                body=str(row["body"]),
                created_at=str(row["created_at"]),
            )
            for row in page_rows
        )
        next_after = replies[-1].id if has_more and replies else None
        return ThreadWithReplies(
            thread=detail,
            replies=replies,
            next_after_reply_id=next_after,
        )

    def get_reply(self, reply_id: int) -> Reply:
        rid = _validate_positive_int(reply_id, "reply_id")
        try:
            with open_connection(self.db_path) as conn:
                row = conn.execute(
                    """
                    SELECT id, thread_id, author, body, created_at
                    FROM replies
                    WHERE id = ?
                    """,
                    (rid,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise StorageError("cannot load reply") from exc
        if row is None:
            raise NotFoundError(f"reply {rid} not found")
        return Reply(
            id=int(row["id"]),
            thread_id=int(row["thread_id"]),
            author=str(row["author"]),
            body=str(row["body"]),
            created_at=str(row["created_at"]),
        )

    def search(
        self,
        query: str,
        limit: int = SEARCH_LIMIT_DEFAULT,
        channel: str | None = None,
        tag: str | None = None,
    ) -> tuple[SearchResult, ...]:
        if not isinstance(query, str):
            raise ValidationError("query must be a string")
        norm_query = query.strip()
        if not 1 <= len(norm_query) <= MAX_QUERY_LENGTH:
            raise ValidationError(f"query must be 1-{MAX_QUERY_LENGTH} characters")
        norm_limit = _validate_limit(limit, SEARCH_LIMIT_MAX)
        channel_filter = _normalize_optional_channel_filter(channel)
        tag_filter = _normalize_optional_tag_filter(tag)
        pattern = f"%{_escape_like(norm_query)}%"

        filter_sql = ""
        filter_params: list[object] = []
        if channel_filter is not None:
            filter_sql += " AND c.slug = ?"
            filter_params.append(channel_filter)
        if tag_filter is not None:
            filter_sql += """
                AND EXISTS (
                    SELECT 1 FROM thread_tags tt
                    JOIN tags tg ON tg.id = tt.tag_id
                    WHERE tt.thread_id = t.id AND tg.name = ?
                )
            """
            filter_params.append(tag_filter)

        try:
            with open_connection(self.db_path) as conn:
                conn.execute("BEGIN")
                try:
                    thread_rows = conn.execute(
                        f"""
                        SELECT t.id, t.author, t.title, t.body, t.created_at,
                               c.slug AS channel
                        FROM threads t
                        JOIN channels c ON c.id = t.channel_id
                        WHERE (t.title LIKE ? ESCAPE '\\' OR t.body LIKE ? ESCAPE '\\')
                        {filter_sql}
                        ORDER BY t.created_at DESC, t.id DESC
                        LIMIT ?
                        """,
                        tuple([pattern, pattern, *filter_params, norm_limit]),
                    ).fetchall()
                    reply_rows = conn.execute(
                        f"""
                        SELECT r.id AS reply_id, r.thread_id, r.author, r.body,
                               r.created_at, t.title, c.slug AS channel
                        FROM replies r
                        JOIN threads t ON t.id = r.thread_id
                        JOIN channels c ON c.id = t.channel_id
                        WHERE r.body LIKE ? ESCAPE '\\'
                        {filter_sql}
                        ORDER BY r.created_at DESC, r.id DESC
                        LIMIT ?
                        """,
                        tuple([pattern, *filter_params, norm_limit]),
                    ).fetchall()
                    hits: list[tuple[tuple[str, int, int], dict[str, object]]] = []
                    for row in thread_rows:
                        hits.append(
                            (
                                (str(row["created_at"]), int(row["id"]), 1),
                                {
                                    "kind": "thread",
                                    "thread_id": int(row["id"]),
                                    "reply_id": None,
                                    "author": str(row["author"]),
                                    "title": str(row["title"]),
                                    "excerpt": _make_excerpt(str(row["body"]), norm_query),
                                    "channel": str(row["channel"]),
                                    "created_at": str(row["created_at"]),
                                },
                            )
                        )
                    for row in reply_rows:
                        hits.append(
                            (
                                (str(row["created_at"]), int(row["reply_id"]), 0),
                                {
                                    "kind": "reply",
                                    "thread_id": int(row["thread_id"]),
                                    "reply_id": int(row["reply_id"]),
                                    "author": str(row["author"]),
                                    "title": str(row["title"]),
                                    "excerpt": _make_excerpt(str(row["body"]), norm_query),
                                    "channel": str(row["channel"]),
                                    "created_at": str(row["created_at"]),
                                },
                            )
                        )
                    hits.sort(key=lambda item: item[0], reverse=True)
                    selected = hits[:norm_limit]
                    thread_ids = sorted({int(hit[1]["thread_id"]) for hit in selected})
                    tags_map = _tags_for_threads(conn, thread_ids)
                finally:
                    conn.execute("COMMIT")
        except (ValidationError, StorageError):
            raise
        except sqlite3.Error as exc:
            raise StorageError("cannot search") from exc

        results: list[SearchResult] = []
        for _, hit in selected:
            thread_id = int(hit["thread_id"])
            results.append(
                SearchResult(
                    kind=str(hit["kind"]),
                    thread_id=thread_id,
                    reply_id=hit["reply_id"],  # type: ignore[arg-type]
                    author=str(hit["author"]),
                    title=str(hit["title"]),
                    excerpt=str(hit["excerpt"]),
                    channel=str(hit["channel"]),
                    tags=tags_map.get(thread_id, ()),
                    created_at=str(hit["created_at"]),
                )
            )
        return tuple(results)
