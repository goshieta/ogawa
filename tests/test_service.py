from __future__ import annotations

import dataclasses
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ogawa.db import connect, init_db
from ogawa.errors import (
    ConflictError,
    NotFoundError,
    StorageError,
    ValidationError,
)
from ogawa.service import (
    ANONYMOUS_AUTHOR,
    DEFAULT_CHANNEL,
    BoardService,
    normalize_author,
    normalize_body,
    normalize_channel,
    normalize_idempotency_key,
    normalize_tag,
    normalize_tags,
    normalize_title,
)
from ogawa.timeutil import format_local_time, to_timezone

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        self.step = timedelta(seconds=1)

    def __call__(self) -> datetime:
        current = self.now
        self.now = self.now + self.step
        return current


@pytest.fixture
def service(tmp_path: Path) -> BoardService:
    return BoardService(str(tmp_path / "data" / "ogawa.db"))


def test_normalize_author() -> None:
    assert normalize_author(None) == ANONYMOUS_AUTHOR
    assert normalize_author("   ") == ANONYMOUS_AUTHOR
    assert normalize_author("  Alice  ") == "Alice"
    assert normalize_author("あ" * 48) == "あ" * 48
    with pytest.raises(ValidationError):
        normalize_author("x" * 49)
    with pytest.raises(ValidationError):
        normalize_author("line\nbreak")
    with pytest.raises(ValidationError):
        normalize_author("tab\there")
    with pytest.raises(ValidationError):
        normalize_author(123)  # type: ignore[arg-type]


def test_normalize_channel() -> None:
    assert normalize_channel(None) == DEFAULT_CHANNEL
    assert normalize_channel("   ") == DEFAULT_CHANNEL
    assert normalize_channel("General") == "general"
    assert normalize_channel(" dev_ops-1 ") == "dev_ops-1"
    for bad in ["bad name", "-leading", "_leading", "a" * 33, "日本語", "a/b", 1]:
        with pytest.raises(ValidationError):
            normalize_channel(bad)  # type: ignore[arg-type]


def test_normalize_title_and_body() -> None:
    assert normalize_title("  hello  ") == "hello"
    assert normalize_body("  body  ") == "body"
    assert normalize_title("x" * 200) == "x" * 200
    assert normalize_body("x" * 65536) == "x" * 65536
    for value in ["", "   ", "x" * 201]:
        with pytest.raises(ValidationError):
            normalize_title(value)
    for value in ["", "   ", "x" * 65537]:
        with pytest.raises(ValidationError):
            normalize_body(value)
    with pytest.raises(ValidationError):
        normalize_title(None)  # type: ignore[arg-type]


def test_normalize_tags() -> None:
    assert normalize_tag("  #Tag  ") == "tag"
    assert normalize_tag("Ｔａｇ") == "tag"
    assert normalize_tag("日本語") == "日本語"
    assert normalize_tags([" B ", "#a", "a", "b"]) == ("a", "b")
    assert normalize_tags(None) == ()
    assert normalize_tags([]) == ()
    for bad in ["", "  ", "#", "two words", "a,b", "bad\x00tag", "x" * 33]:
        with pytest.raises(ValidationError):
            normalize_tag(bad)
    with pytest.raises(ValidationError):
        normalize_tags([f"t{i}" for i in range(11)])
    with pytest.raises(ValidationError):
        normalize_tags("tag")  # type: ignore[arg-type]


def test_normalize_idempotency_key() -> None:
    assert normalize_idempotency_key(None) is None
    assert normalize_idempotency_key("abc") == "abc"
    assert normalize_idempotency_key("x" * 128) == "x" * 128
    for bad in ["", "x" * 129, 1]:
        with pytest.raises(ValidationError):
            normalize_idempotency_key(bad)  # type: ignore[arg-type]


def test_database_initialization_and_seed(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "ogawa.db"
    init_db(db_path)
    init_db(db_path)
    conn = connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"channels", "threads", "replies", "tags", "thread_tags"} <= tables
        rows = conn.execute("SELECT slug FROM channels").fetchall()
        assert [row[0] for row in rows] == ["general"]
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_threads_idempotency_key" in indexes
        assert "idx_replies_idempotency_key" in indexes
    finally:
        conn.close()


def test_init_db_rejects_newer_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "ogawa.db"
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 99")
    finally:
        conn.close()
    with pytest.raises(StorageError):
        init_db(db_path)


def test_create_thread_channel_and_tag_autocreation(service: BoardService) -> None:
    result = service.create_thread(
        "  Hello  ",
        "  World  ",
        channel=" News ",
        tags=["#Release", "release", "日本語"],
    )
    assert result.duplicate is False
    assert result.channel == "news"
    assert result.author == "anonymous"
    assert result.tags == ("release", "日本語")
    assert ISO_UTC.fullmatch(result.created_at)

    detail = service.get_thread(result.thread_id)
    assert detail.thread.title == "Hello"
    assert detail.thread.body == "World"
    assert detail.thread.channel == "news"
    assert detail.thread.author == "anonymous"
    assert detail.thread.tags == ("release", "日本語")
    assert detail.thread.reply_count == 0
    assert detail.replies == ()
    assert detail.next_after_reply_id is None

    channels = {c.slug: c for c in service.channels()}
    assert set(channels) == {"general", "news"}
    assert channels["news"].thread_count == 1
    assert channels["news"].last_activity_at == result.created_at
    assert channels["general"].thread_count == 0
    assert channels["general"].last_activity_at is None

    tags = {t.name: t for t in service.tags()}
    assert tags["release"].thread_count == 1
    assert tags["日本語"].thread_count == 1
    assert tags["release"].last_activity_at == result.created_at


def test_existing_channel_and_tag_reused(service: BoardService) -> None:
    first = service.create_thread("one", "body", channel="ops", tags=["x"])
    second = service.create_thread("two", "body", channel="OPS", tags=["#X"])
    assert first.channel == second.channel == "ops"
    assert service.channels()[-1].slug == "ops"
    assert service.channels()[-1].thread_count == 2
    assert service.tags()[0].name == "x"
    assert service.tags()[0].thread_count == 2


def test_create_thread_validation_has_no_side_effects(service: BoardService) -> None:
    with pytest.raises(ValidationError):
        service.create_thread("", "body", channel="newchan", tags=["newtag"])
    assert set(c.slug for c in service.channels()) == {"general"}
    assert service.tags() == ()


def test_thread_idempotent_duplicate_returns_existing_without_side_effects(
    service: BoardService,
) -> None:
    key = "11111111-1111-1111-1111-111111111111"
    first = service.create_thread("title", "body", channel="c", tags=["t"], idempotency_key=key)
    second = service.create_thread(
        " title ", " body ", channel="C", tags=["#T"], idempotency_key=key
    )
    assert first.duplicate is False
    assert second.duplicate is True
    assert second.thread_id == first.thread_id
    assert second.created_at == first.created_at
    assert second.tags == ("t",)
    assert len(service.list_threads().items) == 1
    assert len(service.channels()) == 2
    assert len(service.tags()) == 1


def test_thread_idempotency_conflict_no_side_effects(service: BoardService) -> None:
    key = "conflict-key"
    first = service.create_thread("title", "body", channel="c", tags=["t"], idempotency_key=key)
    for kwargs in [
        {"title": "other", "body": "body", "channel": "c", "tags": ["t"]},
        {"title": "title", "body": "other", "channel": "c", "tags": ["t"]},
        {"title": "title", "body": "body", "channel": "other", "tags": ["t"]},
        {"title": "title", "body": "body", "channel": "c", "tags": ["other"]},
        {"title": "title", "body": "body", "channel": "c", "tags": []},
        {"title": "title", "body": "body", "channel": "c", "tags": ["t"], "author": "Alice"},
    ]:
        with pytest.raises(ConflictError):
            service.create_thread(idempotency_key=key, **kwargs)
    assert [t.id for t in service.list_threads().items] == [first.thread_id]
    assert set(c.slug for c in service.channels()) == {"general", "c"}
    assert [t.name for t in service.tags()] == ["t"]


def test_reply_updates_parent_atomically_and_in_order(
    service: BoardService, tmp_path: Path
) -> None:
    clock = Clock()
    svc = BoardService(str(tmp_path / "clock.db"), clock=clock)
    created = svc.create_thread("topic", "body")
    thread_created = created.created_at
    reply1 = svc.create_reply(created.thread_id, " first ", author="  Bob ")
    reply2 = svc.create_reply(created.thread_id, "second")

    assert reply1.author == "Bob"
    assert reply2.author == "anonymous"
    assert reply1.created_at > thread_created
    assert reply2.created_at > reply1.created_at
    assert ISO_UTC.fullmatch(reply1.created_at)
    assert reply1.duplicate is False

    detail = svc.get_thread(created.thread_id)
    assert detail.thread.reply_count == 2
    assert detail.thread.last_activity_at == reply2.created_at
    assert [r.id for r in detail.replies] == [reply1.reply_id, reply2.reply_id]
    assert [r.body for r in detail.replies] == ["first", "second"]
    assert [r.author for r in detail.replies] == ["Bob", "anonymous"]


def test_reply_to_missing_thread_raises_not_found(service: BoardService) -> None:
    with pytest.raises(NotFoundError):
        service.create_reply(9999, "hello")
    with pytest.raises(ValidationError):
        service.create_reply(0, "hello")
    with pytest.raises(NotFoundError):
        service.get_thread(9999)


def test_get_reply_returns_target_and_validates(service: BoardService) -> None:
    thread = service.create_thread("topic", "body")
    created = service.create_reply(thread.thread_id, "target body", author="A")
    reply = service.get_reply(created.reply_id)
    assert reply.id == created.reply_id
    assert reply.thread_id == thread.thread_id
    assert reply.author == "A"
    assert reply.body == "target body"
    assert reply.created_at == created.created_at

    with pytest.raises(NotFoundError):
        service.get_reply(9999)
    for bad in [0, -1, True, "1"]:
        with pytest.raises(ValidationError):
            service.get_reply(bad)  # type: ignore[arg-type]


def test_reply_idempotency_duplicate_and_conflict(service: BoardService) -> None:
    thread = service.create_thread("topic", "body")
    other = service.create_thread("other", "body")
    key = "reply-key"
    first = service.create_reply(thread.thread_id, "hello", author="A", idempotency_key=key)
    duplicate = service.create_reply(thread.thread_id, " hello ", author="A", idempotency_key=key)
    assert duplicate.duplicate is True
    assert duplicate.reply_id == first.reply_id
    assert duplicate.created_at == first.created_at

    detail = service.get_thread(thread.thread_id)
    assert detail.thread.reply_count == 1
    assert len(detail.replies) == 1

    for thread_id, body, author in [
        (thread.thread_id, "different", "A"),
        (thread.thread_id, "hello", "B"),
        (other.thread_id, "hello", "A"),
    ]:
        with pytest.raises(ConflictError):
            service.create_reply(thread_id, body, author=author, idempotency_key=key)
    assert service.get_thread(thread.thread_id).thread.reply_count == 1
    assert service.get_thread(other.thread_id).thread.reply_count == 0


def test_idempotency_keys_are_independent_between_tables(service: BoardService) -> None:
    key = "shared-key"
    thread = service.create_thread("topic", "body", idempotency_key=key)
    reply = service.create_reply(thread.thread_id, "reply", idempotency_key=key)
    thread_dup = service.create_thread("topic", "body", idempotency_key=key)
    reply_dup = service.create_reply(thread.thread_id, "reply", idempotency_key=key)
    assert thread.duplicate is False
    assert reply.duplicate is False
    assert thread_dup.duplicate is True
    assert thread_dup.thread_id == thread.thread_id
    assert reply_dup.duplicate is True
    assert reply_dup.reply_id == reply.reply_id


def test_list_ordering_filters_and_keyset_pagination(tmp_path: Path) -> None:
    clock = Clock()
    clock.step = timedelta(seconds=0)
    svc = BoardService(str(tmp_path / "order.db"), clock=clock)
    ids = []
    for index in range(5):
        result = svc.create_thread(
            f"t{index}",
            f"body {index}",
            channel="ops" if index % 2 == 0 else "dev",
            tags=["even"] if index % 2 == 0 else ["odd"],
        )
        ids.append(result.thread_id)

    page1 = svc.list_threads(limit=2)
    assert [item.id for item in page1.items] == [ids[4], ids[3]]
    assert page1.next_before is not None
    page2 = svc.list_threads(limit=2, before=page1.next_before)
    assert [item.id for item in page2.items] == [ids[2], ids[1]]
    assert page2.next_before is not None
    page3 = svc.list_threads(limit=2, before=page2.next_before)
    assert [item.id for item in page3.items] == [ids[0]]
    assert page3.next_before is None

    all_seen = [i.id for p in (page1, page2, page3) for i in p.items]
    assert len(all_seen) == len(set(all_seen)) == 5

    by_channel = svc.list_threads(channel="OPS")
    assert {item.id for item in by_channel.items} == {ids[0], ids[2], ids[4]}
    by_tag = svc.list_threads(tag="#odd")
    assert {item.id for item in by_tag.items} == {ids[1], ids[3]}
    both = svc.list_threads(channel="ops", tag="even")
    assert {item.id for item in both.items} == {ids[0], ids[2], ids[4]}
    assert svc.list_threads(channel="missing").items == ()
    assert svc.list_threads(tag="missing").items == ()
    assert svc.list_threads(channel="ops", tag="odd").items == ()
    assert svc.list_threads(channel="").items == svc.list_threads(channel=None).items
    assert svc.list_threads(tag="").items == svc.list_threads(tag=None).items


def test_list_threads_orders_by_last_activity(service: BoardService) -> None:
    first = service.create_thread("first", "body")
    second = service.create_thread("second", "body")
    service.create_reply(first.thread_id, "bump")
    listed = service.list_threads()
    assert listed.items[0].id == first.thread_id
    assert listed.items[0].reply_count == 1
    assert listed.items[1].id == second.thread_id


def test_list_threads_validation_and_cursor_errors(service: BoardService) -> None:
    for limit in [0, 101, -1, True, "5"]:
        with pytest.raises(ValidationError):
            service.list_threads(limit=limit)  # type: ignore[arg-type]
    for cursor in ["not-a-cursor", "", "e30", "W10"]:
        with pytest.raises(ValidationError):
            service.list_threads(before=cursor)
    with pytest.raises(ValidationError):
        service.list_threads(channel="bad channel")
    with pytest.raises(ValidationError):
        service.list_threads(tag="bad tag")


def test_get_thread_reply_pagination(service: BoardService) -> None:
    thread = service.create_thread("topic", "body")
    reply_ids = [
        service.create_reply(thread.thread_id, f"reply {i}").reply_id for i in range(5)
    ]
    first = service.get_thread(thread.thread_id, limit=2)
    assert [r.id for r in first.replies] == reply_ids[:2]
    assert first.next_after_reply_id == reply_ids[1]
    second = service.get_thread(
        thread.thread_id, after_reply_id=first.next_after_reply_id, limit=2
    )
    assert [r.id for r in second.replies] == reply_ids[2:4]
    assert second.next_after_reply_id == reply_ids[3]
    third = service.get_thread(
        thread.thread_id, after_reply_id=second.next_after_reply_id, limit=2
    )
    assert [r.id for r in third.replies] == reply_ids[4:]
    assert third.next_after_reply_id is None
    for limit in [0, 201]:
        with pytest.raises(ValidationError):
            service.get_thread(thread.thread_id, limit=limit)
    with pytest.raises(ValidationError):
        service.get_thread(thread.thread_id, after_reply_id=0)


def test_tag_listing_order_by_usage(service: BoardService) -> None:
    service.create_thread("one", "body", tags=["rare", "common"])
    service.create_thread("two", "body", tags=["common"])
    service.create_thread("three", "body", tags=["common"])
    tags = service.tags()
    assert [t.name for t in tags] == ["common", "rare"]
    assert [t.thread_count for t in tags] == [3, 1]


def test_search_matches_threads_and_replies_with_filters(service: BoardService) -> None:
    t1 = service.create_thread(
        "Alpha title", "body with needle here", channel="ops", tags=["x"]
    )
    t2 = service.create_thread("Needle in title", "unrelated body", channel="dev", tags=["y"])
    r = service.create_reply(t1.thread_id, "reply needle target", author="Replier")
    t3 = service.create_thread("other", "nothing", channel="ops", tags=["y"])

    results = service.search("needle")
    assert len(results) == 3
    kinds = {(item.kind, item.thread_id, item.reply_id) for item in results}
    assert kinds == {
        ("thread", t1.thread_id, None),
        ("thread", t2.thread_id, None),
        ("reply", t1.thread_id, r.reply_id),
    }
    reply_hit = next(item for item in results if item.kind == "reply")
    assert reply_hit.title == "Alpha title"
    assert reply_hit.channel == "ops"
    assert reply_hit.tags == ("x",)
    assert reply_hit.author == "Replier"
    assert "needle" in reply_hit.excerpt

    only_ops = service.search("needle", channel="ops")
    assert {item.thread_id for item in only_ops} == {t1.thread_id}
    only_tag_y = service.search("needle", tag="#Y")
    assert {item.thread_id for item in only_tag_y} == {t2.thread_id}
    both = service.search("needle", channel="ops", tag="x")
    assert {item.thread_id for item in both} == {t1.thread_id}
    assert service.search("needle", channel="missing") == ()
    assert service.search("needle", tag="missing") == ()
    assert service.search("not-present-anywhere") == ()
    _ = t3


def test_search_like_wildcards_are_escaped(service: BoardService) -> None:
    service.create_thread("percent 100% done", "body with 50% mark")
    service.create_thread("underscore", "body_with_underscore")
    service.create_thread("backslash", r"path C:\temp")
    service.create_thread("plain", "nothing special")

    percent = service.search("100%")
    assert len(percent) == 1
    assert percent[0].title == "percent 100% done"
    percent_any = service.search("%")
    assert len(percent_any) == 1

    underscore = service.search("_")
    assert len(underscore) == 1
    assert underscore[0].title == "underscore"

    backslash = service.search("\\")
    assert len(backslash) == 1
    assert backslash[0].title == "backslash"

    no_match = service.search("body_%")
    assert no_match == ()


def test_search_ordering_and_limit_validation(tmp_path: Path) -> None:
    clock = Clock()
    svc = BoardService(str(tmp_path / "search.db"), clock=clock)
    ids = [svc.create_thread(f"match {i}", "body", channel="c").thread_id for i in range(3)]
    results = svc.search("match")
    assert [r.thread_id for r in results] == list(reversed(ids))
    assert len(svc.search("match", limit=2)) == 2
    for bad_limit in [0, 51, True]:
        with pytest.raises(ValidationError):
            svc.search("match", limit=bad_limit)  # type: ignore[arg-type]
    for bad_query in ["", "   "]:
        with pytest.raises(ValidationError):
            svc.search(bad_query)


def test_thread_creation_rolls_back_on_storage_failure(service: BoardService) -> None:
    conn = sqlite3.connect(service.db_path)
    try:
        conn.execute(
            """
            CREATE TRIGGER fail_thread_tags BEFORE INSERT ON thread_tags
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(StorageError):
        service.create_thread("title", "body", channel="newchan", tags=["newtag"])
    assert set(c.slug for c in service.channels()) == {"general"}
    assert service.tags() == ()
    assert service.list_threads().items == ()


def test_reply_creation_rolls_back_parent_update_on_failure(service: BoardService) -> None:
    thread = service.create_thread("title", "body")
    conn = sqlite3.connect(service.db_path)
    try:
        conn.execute(
            """
            CREATE TRIGGER fail_replies BEFORE INSERT ON replies
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(StorageError):
        service.create_reply(thread.thread_id, "reply")
    detail = service.get_thread(thread.thread_id)
    assert detail.thread.reply_count == 0
    assert detail.replies == ()
    assert detail.thread.last_activity_at == thread.created_at


def test_concurrent_thread_and_reply_writes(tmp_path: Path) -> None:
    svc = BoardService(str(tmp_path / "concurrent.db"))

    def create_thread(index: int) -> int:
        return svc.create_thread(f"thread {index}", f"body {index}").thread_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        thread_ids = list(pool.map(create_thread, range(24)))
    assert len(set(thread_ids)) == 24
    assert len(svc.list_threads(limit=100).items) == 24

    parent = thread_ids[0]

    def create_reply(index: int) -> int:
        return svc.create_reply(parent, f"reply {index}").reply_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        reply_ids = list(pool.map(create_reply, range(30)))
    assert len(set(reply_ids)) == 30
    detail = svc.get_thread(parent, limit=200)
    assert detail.thread.reply_count == 30
    assert len(detail.replies) == 30


def test_concurrent_same_idempotency_key_yields_one_post(tmp_path: Path) -> None:
    svc = BoardService(str(tmp_path / "concurrent-idem.db"))

    def create(_: int):
        return svc.create_thread(
            "same title",
            "same body",
            channel="same",
            tags=["same"],
            idempotency_key="same-key",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(create, range(16)))
    assert len({r.thread_id for r in results}) == 1
    assert sum(1 for r in results if r.duplicate is False) == 1
    assert sum(1 for r in results if r.duplicate is True) == 15
    assert len(svc.list_threads().items) == 1
    assert [c.slug for c in svc.channels()] == ["general", "same"]


def test_timezone_display_helper() -> None:
    timestamp = "2026-01-01T15:30:00.000000Z"
    local = to_timezone(timestamp, "Asia/Tokyo")
    assert local.year == 2026
    assert local.month == 1
    assert local.day == 2
    assert local.hour == 0
    assert local.minute == 30
    assert format_local_time(timestamp, "Asia/Tokyo") == "2026-01-02 00:30:00 +0900"
    assert format_local_time(timestamp, "UTC") == "2026-01-01 15:30:00 +0000"


def test_result_models_are_frozen(service: BoardService) -> None:
    thread = service.create_thread("title", "body", tags=["t"])
    detail = service.get_thread(thread.thread_id)
    with pytest.raises(dataclasses.FrozenInstanceError):
        detail.thread.title = "changed"  # type: ignore[misc]
