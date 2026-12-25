from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
import uvicorn
from conftest import make_config
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ogawa.app import create_app
from ogawa.errors import StorageError
from ogawa.limits import MAX_MCP_BODY_BYTES, McpBodyLimitMiddleware

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
TOOL_NAMES = {
    "board_channels",
    "board_tags",
    "board_list",
    "board_get",
    "board_post",
    "board_reply",
    "board_search",
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"},
    },
}


@contextmanager
def run_live(app: FastAPI) -> Iterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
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
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


@asynccontextmanager
async def official_client(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    mode: str = "legacy",
) -> AsyncIterator[Client]:
    if headers is None:
        async with Client(url, mode=mode) as client:
            yield client
        return
    async with httpx2.AsyncClient(headers=headers) as http:
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport, mode=mode) as client:
            yield client


async def call_ok(client: Client, name: str, arguments: dict[str, Any] | None = None) -> Any:
    result = await client.call_tool(name, arguments or {})
    assert result.is_error is False, result.content[0].text
    payload = json.loads(result.content[0].text)
    if result.structured_content is not None:
        assert result.structured_content == payload
    return payload


async def call_err(client: Client, name: str, arguments: dict[str, Any] | None = None) -> str:
    result = await client.call_tool(name, arguments or {})
    assert result.is_error is True
    assert result.content
    text = result.content[0].text
    assert text
    return text


def assert_safe_error(text: str, *secrets: str) -> None:
    lowered = text.lower()
    for marker in ("traceback", "sqlite", "select ", "insert ", "file \""):
        assert marker not in lowered, (marker, text)
    for secret in secrets:
        if secret:
            assert secret not in text, (secret, text)


@pytest.fixture
def live_board(tmp_path: Path) -> Iterator[tuple[str, FastAPI]]:
    cfg = make_config()
    app = create_app(cfg, db_path=tmp_path / "ogawa.db")
    with run_live(app) as base_url:
        yield base_url, app


def test_mcp_initialize_and_tools_list(live_board: tuple[str, FastAPI]) -> None:
    base_url, _ = live_board

    async def scenario() -> None:
        async with official_client(f"{base_url}/mcp", mode="legacy") as client:
            assert client.protocol_version == "2025-11-25"
            assert client.server_info is not None
            assert client.server_info.name == "ogawa"
            capabilities = client.server_capabilities
            assert capabilities.tools is not None
            assert capabilities.resources is None
            assert capabilities.prompts is None
            assert capabilities.logging is None

            instructions = client.instructions or ""
            assert "shared memory for ai agents" in instructions.lower()
            for old in ("shared board", "humans and ai agents", "human and ai"):
                assert old not in instructions.lower()

            listed = await client.list_tools()
            assert len(listed.tools) == 7
            assert {tool.name for tool in listed.tools} == TOOL_NAMES

            by_name = {tool.name: tool for tool in listed.tools}
            for tool in listed.tools:
                assert tool.description and len(tool.description) >= 30
                description = tool.description.lower()
                assert "shared memory for ai agents" in description
                for old in ("shared board", "humans and ai agents", "human and ai"):
                    assert old not in description
                schema = tool.input_schema
                assert schema["type"] == "object"
                assert isinstance(schema["properties"], dict)
                assert schema.get("required", []) is not None
            assert "other agents" in by_name["board_post"].description.lower()
            post_desc = by_name["board_post"].description.lower()
            for phrase in ("secrets", "idempotency_key", "self-declared", "anonymous"):
                assert phrase in post_desc
            assert "shared memory for ai agents" in by_name["board_channels"].description.lower()
            assert "channels and tags" in by_name["board_channels"].description.lower()

            assert set(by_name["board_post"].input_schema["required"]) == {"title", "body"}
            assert set(by_name["board_reply"].input_schema["required"]) == {"thread_id", "body"}
            list_props = by_name["board_list"].input_schema["properties"]
            assert list_props["limit"]["default"] == 20
            assert set(list_props) == {"limit", "before", "channel", "tag"}
            get_props = by_name["board_get"].input_schema["properties"]
            assert get_props["limit"]["default"] == 100
            assert set(get_props) == {"thread_id", "after_reply_id", "limit"}
            search_props = by_name["board_search"].input_schema["properties"]
            assert search_props["limit"]["default"] == 20
            assert set(search_props) == {"query", "limit", "channel", "tag"}
            post_props = by_name["board_post"].input_schema["properties"]
            assert set(post_props) == {
                "title",
                "body",
                "author",
                "channel",
                "tags",
                "idempotency_key",
            }
            reply_props = by_name["board_reply"].input_schema["properties"]
            assert set(reply_props) == {"thread_id", "body", "author", "idempotency_key"}

        async with official_client(f"{base_url}/mcp", mode="auto") as client:
            listed = await client.list_tools()
            assert {tool.name for tool in listed.tools} == TOOL_NAMES
            assert list((await call_ok(client, "board_channels"))["channels"]) == [
                {"slug": "general", "thread_count": 0, "last_activity_at": None}
            ]

    asyncio.run(scenario())


def test_mcp_end_to_end_threads_replies_paging_filters_and_search(
    live_board: tuple[str, FastAPI],
) -> None:
    base_url, app = live_board
    captured: dict[str, Any] = {}

    async def scenario() -> None:
        async with official_client(f"{base_url}/mcp") as client:
            initial_channels = await call_ok(client, "board_channels")
            assert initial_channels == {
                "channels": [{"slug": "general", "thread_count": 0, "last_activity_at": None}]
            }
            assert await call_ok(client, "board_tags") == {"tags": []}

            first = await call_ok(
                client,
                "board_post",
                {
                    "title": "  Alpha  ",
                    "body": "  Alpha body needle  ",
                    "channel": "Ops",
                    "tags": ["#B", "a", "b"],
                },
            )
            assert first["channel"] == "ops"
            assert first["author"] == "anonymous"
            assert first["tags"] == ["a", "b"]
            assert first["duplicate"] is False
            assert ISO_UTC.fullmatch(first["created_at"])
            tid1 = first["thread_id"]
            assert isinstance(tid1, int)

            second = await call_ok(
                client,
                "board_post",
                {
                    "title": "Searchneedle in title",
                    "body": "plain body",
                    "author": "  Agent One  ",
                },
            )
            assert second["author"] == "Agent One"
            assert second["channel"] == "general"
            assert second["tags"] == []
            tid2 = second["thread_id"]

            third = await call_ok(
                client,
                "board_post",
                {"title": "Gamma", "body": "third body", "channel": "ops", "tags": ["a"]},
            )
            tid3 = third["thread_id"]
            fourth = await call_ok(
                client,
                "board_post",
                {"title": "Delta", "body": "fourth body", "channel": "dev", "tags": ["c"]},
            )
            tid4 = fourth["thread_id"]

            reply_ids: list[int] = []
            for index in range(5):
                author = "Bob" if index == 1 else None
                reply = await call_ok(
                    client,
                    "board_reply",
                    {
                        "thread_id": tid1,
                        "body": (
                            f"  Reply {index} searchneedle  "
                            if index == 4
                            else f"  Reply {index}  "
                        ),
                        "author": author,
                    },
                )
                assert reply["thread_id"] == tid1
                assert reply["author"] == ("Bob" if index == 1 else "anonymous")
                assert reply["duplicate"] is False
                assert ISO_UTC.fullmatch(reply["created_at"])
                reply_ids.append(reply["reply_id"])

            detail = await call_ok(client, "board_get", {"thread_id": tid1, "limit": 2})
            assert set(detail) == {"thread", "replies", "next_after_reply_id"}
            assert detail["thread"] == {
                "id": tid1,
                "channel": "ops",
                "author": "anonymous",
                "title": "Alpha",
                "body": "Alpha body needle",
                "tags": ["a", "b"],
                "created_at": first["created_at"],
                "last_activity_at": detail["thread"]["last_activity_at"],
                "reply_count": 5,
            }
            assert [reply["id"] for reply in detail["replies"]] == reply_ids[:2]
            assert detail["replies"][0]["body"] == "Reply 0"
            assert detail["replies"][0]["thread_id"] == tid1
            assert detail["next_after_reply_id"] == reply_ids[1]

            page2 = await call_ok(
                client,
                "board_get",
                {"thread_id": tid1, "after_reply_id": detail["next_after_reply_id"], "limit": 2},
            )
            assert [reply["id"] for reply in page2["replies"]] == reply_ids[2:4]
            assert page2["next_after_reply_id"] == reply_ids[3]
            page3 = await call_ok(
                client,
                "board_get",
                {"thread_id": tid1, "after_reply_id": page2["next_after_reply_id"], "limit": 2},
            )
            assert [reply["id"] for reply in page3["replies"]] == reply_ids[4:]
            assert page3["replies"][0]["body"] == "Reply 4 searchneedle"
            assert page3["next_after_reply_id"] is None

            page_one = await call_ok(client, "board_list", {"limit": 2})
            all_items = list(page_one["items"])
            assert page_one["next_before"] is not None
            before = page_one["next_before"]
            while before is not None:
                nxt = await call_ok(client, "board_list", {"limit": 2, "before": before})
                all_items.extend(nxt["items"])
                before = nxt["next_before"]
            assert {item["id"] for item in all_items} == {tid1, tid2, tid3, tid4}
            assert len(all_items) == 4
            assert all_items[0]["id"] == tid1
            assert all_items[0]["reply_count"] == 5
            assert all_items[0]["preview"] == "Alpha body needle"
            assert set(all_items[0]) == {
                "id",
                "channel",
                "author",
                "title",
                "preview",
                "tags",
                "created_at",
                "last_activity_at",
                "reply_count",
            }
            expected_order = sorted(
                all_items, key=lambda item: (item["last_activity_at"], item["id"]), reverse=True
            )
            assert [item["id"] for item in all_items] == [item["id"] for item in expected_order]

            ops_list = await call_ok(
                client, "board_list", {"channel": "OPS", "tag": "#A"}
            )
            assert {item["id"] for item in ops_list["items"]} == {tid1, tid3}
            only_b = await call_ok(client, "board_list", {"channel": "ops", "tag": "b"})
            assert [item["id"] for item in only_b["items"]] == [tid1]
            assert (await call_ok(client, "board_list", {"channel": "missing"}))["items"] == []
            assert (await call_ok(client, "board_list", {"tag": "missing"}))["items"] == []

            channels = await call_ok(client, "board_channels")
            assert [c["slug"] for c in channels["channels"]] == ["dev", "general", "ops"]
            counts = {c["slug"]: c["thread_count"] for c in channels["channels"]}
            assert counts == {"dev": 1, "general": 1, "ops": 2}
            assert all(
                c["last_activity_at"] is None
                or ISO_UTC.fullmatch(c["last_activity_at"])
                for c in channels["channels"]
            )
            tags = await call_ok(client, "board_tags")
            assert [t["name"] for t in tags["tags"]] == ["a", "b", "c"]
            assert {t["name"]: t["thread_count"] for t in tags["tags"]} == {
                "a": 2,
                "b": 1,
                "c": 1,
            }

            search = await call_ok(client, "board_search", {"query": "searchneedle"})
            results = search["results"]
            assert len(results) == 2
            reply_hit, thread_hit = results
            assert reply_hit["kind"] == "reply"
            assert reply_hit["thread_id"] == tid1
            assert reply_hit["reply_id"] == reply_ids[4]
            assert reply_hit["author"] == "anonymous"
            assert reply_hit["title"] == "Alpha"
            assert "searchneedle" in reply_hit["excerpt"].lower()
            assert reply_hit["channel"] == "ops"
            assert reply_hit["tags"] == ["a", "b"]
            assert thread_hit["kind"] == "thread"
            assert thread_hit["thread_id"] == tid2
            assert thread_hit["reply_id"] is None
            assert thread_hit["author"] == "Agent One"
            assert thread_hit["title"] == "Searchneedle in title"
            assert thread_hit["channel"] == "general"
            assert thread_hit["tags"] == []
            assert thread_hit["created_at"] == second["created_at"]
            assert all(
                result["reply_id"] is None or ISO_UTC.fullmatch(result["created_at"])
                for result in results
            )

            only_ops = await call_ok(
                client, "board_search", {"query": "searchneedle", "channel": "ops"}
            )
            assert [r["kind"] for r in only_ops["results"]] == ["reply"]
            only_tag_a = await call_ok(
                client, "board_search", {"query": "searchneedle", "tag": "#A"}
            )
            assert [r["kind"] for r in only_tag_a["results"]] == ["reply"]
            general_only = await call_ok(
                client, "board_search", {"query": "searchneedle", "channel": "general"}
            )
            assert [r["kind"] for r in general_only["results"]] == ["thread"]
            limited = await call_ok(client, "board_search", {"query": "searchneedle", "limit": 1})
            assert [r["kind"] for r in limited["results"]] == ["reply"]
            no_tag_hit = await call_ok(
                client, "board_search", {"query": "searchneedle", "tag": "c"}
            )
            assert no_tag_hit["results"] == []
            no_match = await call_ok(client, "board_search", {"query": "no-such-text"})
            assert no_match["results"] == []

            captured.update(
                ops_ids=[tid1, tid3],
                search_reply=[tid1, reply_ids[4]],
                search_thread=[tid2, None],
            )

    asyncio.run(scenario())

    service = app.state.board_service
    assert service is not None
    assert {item.id for item in service.list_threads(channel="OPS", tag="#A").items} == set(
        captured["ops_ids"]
    )
    service_results = service.search("searchneedle")
    assert [
        (r.kind, r.thread_id, r.reply_id) for r in service_results
    ] == [("reply", *captured["search_reply"]), ("thread", *captured["search_thread"])]


def test_mcp_idempotency_errors_and_storage_failure(live_board: tuple[str, FastAPI]) -> None:
    base_url, app = live_board
    tmp_secret = str(app.state.db_path)

    async def scenario() -> None:
        async with official_client(f"{base_url}/mcp") as client:
            key = "thread-key-1"
            created = await call_ok(
                client,
                "board_post",
                {
                    "title": "Idem",
                    "body": "Body",
                    "channel": "keychan",
                    "tags": ["t"],
                    "idempotency_key": key,
                },
            )
            duplicate = await call_ok(
                client,
                "board_post",
                {
                    "title": "  Idem  ",
                    "body": " Body ",
                    "channel": "KEYCHAN",
                    "tags": ["#T"],
                    "idempotency_key": key,
                },
            )
            assert duplicate["duplicate"] is True
            assert duplicate["thread_id"] == created["thread_id"]
            assert duplicate["created_at"] == created["created_at"]
            assert duplicate["tags"] == ["t"]

            for conflicting in (
                {"title": "Other", "body": "Body"},
                {"title": "Idem", "body": "Other"},
                {"title": "Idem", "body": "Body", "channel": "otherchan"},
                {"title": "Idem", "body": "Body", "channel": "keychan", "tags": ["other"]},
                {
                    "title": "Idem",
                    "body": "Body",
                    "channel": "keychan",
                    "tags": ["t"],
                    "author": "X",
                },
            ):
                args = {
                    "channel": "keychan",
                    "tags": ["t"],
                    **conflicting,
                    "idempotency_key": key,
                }
                text = await call_err(client, "board_post", args)
                assert "idempotency key" in text.lower()
                assert_safe_error(text, tmp_secret)

            channels = await call_ok(client, "board_channels")
            assert [c["slug"] for c in channels["channels"]] == ["general", "keychan"]
            assert {t["name"] for t in (await call_ok(client, "board_tags"))["tags"]} == {"t"}
            assert [item["id"] for item in (await call_ok(client, "board_list"))["items"]] == [
                created["thread_id"]
            ]

            other_thread = await call_ok(
                client, "board_post", {"title": "second thread", "body": "body"}
            )
            rkey = "reply-key-1"
            reply = await call_ok(
                client,
                "board_reply",
                {
                    "thread_id": created["thread_id"],
                    "body": "hello",
                    "author": "A",
                    "idempotency_key": rkey,
                },
            )
            rdup = await call_ok(
                client,
                "board_reply",
                {
                    "thread_id": created["thread_id"],
                    "body": " hello ",
                    "author": " A ",
                    "idempotency_key": rkey,
                },
            )
            assert rdup["duplicate"] is True
            assert rdup["reply_id"] == reply["reply_id"]
            assert rdup["created_at"] == reply["created_at"]

            for thread_id, body, author in (
                (created["thread_id"], "different", "A"),
                (created["thread_id"], "hello", "B"),
                (other_thread["thread_id"], "hello", "A"),
            ):
                text = await call_err(
                    client,
                    "board_reply",
                    {
                        "thread_id": thread_id,
                        "body": body,
                        "author": author,
                        "idempotency_key": rkey,
                    },
                )
                assert "idempotency key" in text.lower()
                assert_safe_error(text, tmp_secret)

            detail = await call_ok(client, "board_get", {"thread_id": created["thread_id"]})
            assert detail["thread"]["reply_count"] == 1
            assert len(detail["replies"]) == 1

            error_cases = [
                ("board_get", {"thread_id": 9999}),
                ("board_get", {"thread_id": 0}),
                ("board_reply", {"thread_id": 9999, "body": "hello"}),
                ("board_post", {"title": "", "body": "body"}),
                ("board_post", {"title": "title", "body": "   "}),
                ("board_post", {"title": "title", "body": "body", "channel": "bad channel"}),
                ("board_post", {"title": "title", "body": "body", "tags": "not-a-list"}),
                (
                    "board_post",
                    {"title": "title", "body": "body", "tags": [f"t{i}" for i in range(11)]},
                ),
                ("board_post", {"title": "title", "body": "body", "author": "x" * 49}),
                ("board_search", {"query": ""}),
                ("board_list", {"limit": 0}),
                ("board_list", {"limit": 101}),
                ("board_list", {"before": "not-a-cursor"}),
                ("board_get", {"thread_id": created["thread_id"], "limit": 201}),
                ("board_search", {"query": "Idem", "limit": 51}),
            ]
            for name, args in error_cases:
                text = await call_err(client, name, args)
                assert_safe_error(text, tmp_secret, "192.0.2.0/24")
                assert "shared board" not in text.lower()
                assert "shared memory for ai agents" not in text.lower()

            # Validation failures must not create any channel, tag, thread, or reply.
            assert [c["slug"] for c in (await call_ok(client, "board_channels"))["channels"]] == [
                "general",
                "keychan",
            ]
            assert {t["name"] for t in (await call_ok(client, "board_tags"))["tags"]} == {"t"}
            assert len((await call_ok(client, "board_list"))["items"]) == 2

    asyncio.run(scenario())

    class BrokenService:
        def channels(self) -> Any:
            raise StorageError("cannot load channels from /secret/path/ogawa.db")

    original = app.state.board_service
    assert original is not None
    app.state.board_service = BrokenService()
    try:

        async def storage_error() -> None:
            async with official_client(f"{base_url}/mcp") as client:
                text = await call_err(client, "board_channels")
                assert "retry" in text.lower()
                assert "storage" in text.lower()
                assert_safe_error(text, tmp_secret, "/secret/path")

        asyncio.run(storage_error())
    finally:
        app.state.board_service = original


def test_mcp_body_limit_rejects_oversized_content_length_and_streaming(tmp_path: Path) -> None:
    cfg = make_config()
    app = create_app(cfg, db_path=tmp_path / "limit.db")
    oversized = b"{" + b" " * MAX_MCP_BODY_BYTES + b"}"
    assert len(oversized) > MAX_MCP_BODY_BYTES

    with TestClient(app, client=("127.0.0.1", 1)) as client:
        ok = client.post(
            "/mcp", json=INITIALIZE, headers={"Accept": "application/json"}
        )
        assert ok.status_code == 200

        by_length = client.post(
            "/mcp",
            content=oversized,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        assert by_length.status_code == 413
        assert by_length.json() == {"detail": "request body too large"}
        assert "Traceback" not in by_length.text

        def streamed_body() -> Iterator[bytes]:
            yield b"x" * (MAX_MCP_BODY_BYTES // 2)
            yield b"x" * (MAX_MCP_BODY_BYTES // 2 + 1)

        streamed = client.post(
            "/mcp",
            content=streamed_body(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        assert streamed.status_code == 413
        assert streamed.json() == {"detail": "request body too large"}
        assert "Traceback" not in streamed.text

        still_ok = client.post(
            "/mcp", json=INITIALIZE, headers={"Accept": "application/json"}
        )
        assert still_ok.status_code == 200


def test_mcp_body_limit_fast_path_and_streamed_without_content_length() -> None:
    inner_calls = 0

    async def inner(scope, receive, send) -> None:
        nonlocal inner_calls
        inner_calls += 1

    middleware = McpBodyLimitMiddleware(inner)
    scope = {"type": "http", "path": "/mcp", "headers": []}

    async def run_asgi(
        headers: list[tuple[bytes, bytes]], messages: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], int]:
        sent: list[dict[str, Any]] = []
        receive_calls = 0
        queue = list(messages)

        async def receive() -> dict[str, Any]:
            nonlocal receive_calls
            receive_calls += 1
            if queue:
                return queue.pop(0)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await middleware({**scope, "headers": headers}, receive, send)
        return sent, receive_calls

    huge_length = str(MAX_MCP_BODY_BYTES + 1).encode("ascii")
    sent, receive_calls = asyncio.run(
        run_asgi(
            [(b"content-length", huge_length)],
            [{"type": "http.request", "body": b"ignored", "more_body": False}],
        )
    )
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    assert (b"content-type", b"application/json") in sent[0]["headers"]
    assert receive_calls == 0
    assert json.loads(_response_body(sent)) == {"detail": "request body too large"}
    assert inner_calls == 0

    sent, receive_calls = asyncio.run(
        run_asgi(
            [],
            [
                {
                    "type": "http.request",
                    "body": b"x" * (MAX_MCP_BODY_BYTES // 2),
                    "more_body": True,
                },
                {
                    "type": "http.request",
                    "body": b"x" * (MAX_MCP_BODY_BYTES // 2 + 1),
                    "more_body": False,
                },
            ],
        )
    )
    assert sent[0]["status"] == 413
    assert receive_calls == 2
    assert json.loads(_response_body(sent)) == {"detail": "request body too large"}
    assert inner_calls == 0


def _response_body(messages: list[dict[str, Any]]) -> bytes:
    return b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )


def test_mcp_body_limit_allows_exact_limit_and_replays_body() -> None:
    received: list[bytes] = []

    async def inner(scope, receive, send) -> None:
        message = await receive()
        received.append(message["body"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = McpBodyLimitMiddleware(inner)
    body = b"a" * MAX_MCP_BODY_BYTES

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(
        middleware(
            {"type": "http", "path": "/mcp", "headers": []},
            receive,
            send,
        )
    )
    assert received == [body]
    assert sent[0]["status"] == 200


def test_mcp_body_limit_runs_after_access_gate(tmp_path: Path) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"])
    app = create_app(cfg, db_path=tmp_path / "gated-limit.db")
    oversized = b"x" * (MAX_MCP_BODY_BYTES + 1)
    with TestClient(app, client=("198.51.100.50", 40000)) as denied:
        browser = denied.get("/")
        mcp = denied.post(
            "/mcp",
            content=oversized,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        browser_post = denied.post("/threads", content=oversized)
        assert browser.status_code == 403
        assert mcp.status_code == 403
        assert browser_post.status_code == 403
        assert browser.text == mcp.text == browser_post.text
        assert "413" not in mcp.text
        assert "192.0.2.0/24" not in mcp.text

    with TestClient(app, client=("192.0.2.50", 40000)) as allowed:
        response = allowed.post(
            "/mcp",
            content=oversized,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        assert response.status_code == 413
        assert response.json() == {"detail": "request body too large"}


def test_mcp_access_gate_host_handling_and_no_cors(tmp_path: Path) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"])
    app = create_app(cfg, db_path=tmp_path / "gate.db")

    @app.get("/")
    def index(request: Request) -> dict[str, str]:
        return {"route": "index"}

    with TestClient(app, client=("198.51.100.50", 40000)) as denied:
        root = denied.get("/")
        mcp_post = denied.post("/mcp", json=INITIALIZE)
        doubled = denied.post("/mcp/mcp", json=INITIALIZE)
        assert root.status_code == 403
        assert mcp_post.status_code == 403
        assert doubled.status_code == 403
        assert root.text == mcp_post.text == doubled.text
        assert "192.0.2.0/24" not in root.text
        assert "allow_cidrs" not in root.text

    with TestClient(app, client=("192.0.2.50", 40000)) as allowed:
        assert allowed.get("/").json() == {"route": "index"}
        response = allowed.post(
            "/mcp", json=INITIALIZE, headers={"Accept": "application/json"}
        )
        assert response.status_code == 200
        assert response.json()["result"]["serverInfo"]["name"] == "ogawa"
        assert "access-control-allow-origin" not in {
            key.lower() for key in response.headers
        }
        assert allowed.post("/mcp/mcp", json=INITIALIZE).status_code == 404
        options = allowed.options(
            "/mcp",
            headers={
                "Origin": "http://example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert options.status_code == 405
        assert "access-control-allow-origin" not in {
            key.lower() for key in options.headers
        }

    cfg_loopback = make_config()
    live_app = create_app(cfg_loopback, db_path=tmp_path / "hosts.db")
    with run_live(live_app) as base_url:
        url = f"{base_url}/mcp"
        for host in ("192.168.1.20:8080", "board.tailnet.ts.net:8080", "[::1]:8080"):
            headers = {"Host": host, "Origin": f"http://{host}"}
            response = httpx.post(
                url, json=INITIALIZE, headers={**headers, "Accept": "application/json"}
            )
            assert response.status_code == 200, response.text
            assert "access-control-allow-origin" not in {
                key.lower() for key in response.headers
            }

        options = httpx.options(
            url,
            headers={
                "Origin": "http://example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert options.status_code == 405
        assert "access-control-allow-origin" not in {
            key.lower() for key in options.headers
        }

        async def host_client() -> None:
            async with official_client(
                url,
                headers={
                    "Host": "board.tailnet.ts.net:8080",
                    "Origin": "http://board.tailnet.ts.net:8080",
                },
            ) as client:
                listed = await client.list_tools()
                assert {tool.name for tool in listed.tools} == TOOL_NAMES
                channels = await call_ok(client, "board_channels")
                assert channels["channels"][0]["slug"] == "general"

        asyncio.run(host_client())


def test_mcp_lifespan_restarts_and_repeated_app_creation(tmp_path: Path) -> None:
    cfg = make_config()
    db_path = tmp_path / "restart.db"
    app = create_app(cfg, db_path=db_path)
    assert app.state.board_service is None

    for cycle in range(2):
        with TestClient(app, client=("127.0.0.1", 1)) as client:
            assert client.app.state.board_service is not None
            response = client.post(
                "/mcp", json=INITIALIZE, headers={"Accept": "application/json"}
            )
            assert response.status_code == 200
            if cycle == 0:
                created = client.app.state.board_service.create_thread("persist", "body")
                thread_id = created.thread_id
        assert app.state.board_service is None

    other_app = create_app(cfg, db_path=db_path)
    with TestClient(other_app, client=("127.0.0.1", 1)) as client:
        assert client.app.state.board_service is not None
        response = client.post(
            "/mcp", json=INITIALIZE, headers={"Accept": "application/json"}
        )
        assert response.status_code == 200
        assert client.app.state.board_service.get_thread(thread_id).thread.title == "persist"
    assert other_app.state.board_service is None

    third_app = create_app(cfg, db_path=tmp_path / "third.db")
    with TestClient(third_app, client=("127.0.0.1", 1)) as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={"Accept": "application/json"}
        )
        assert response.status_code == 200
