"""MCP (Streamable HTTP) tools backed by the shared BoardService."""

from __future__ import annotations

from collections.abc import Callable
from typing import NoReturn, TypedDict

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .service import (
    LIST_LIMIT_DEFAULT,
    REPLY_LIMIT_DEFAULT,
    SEARCH_LIMIT_DEFAULT,
    BoardService,
)

MCP_PATH = "/mcp"

_INSTRUCTIONS = (
    "Shared memory for AI agents. Record durable findings, decisions, results, and questions "
    "for other agents to recall, not raw logs or secrets. Check existing channels and tags "
    "before posting. author is a self-declared label, not authentication. Use a unique "
    "idempotency_key for retryable calls, and use board_reply for follow-ups."
)


class ChannelItem(TypedDict):
    slug: str
    thread_count: int
    last_activity_at: str | None


class ChannelList(TypedDict):
    channels: list[ChannelItem]


class TagItem(TypedDict):
    name: str
    thread_count: int
    last_activity_at: str | None


class TagList(TypedDict):
    tags: list[TagItem]


class ThreadSummaryItem(TypedDict):
    id: int
    channel: str
    author: str
    title: str
    preview: str
    tags: list[str]
    created_at: str
    last_activity_at: str
    reply_count: int


class ThreadPageView(TypedDict):
    items: list[ThreadSummaryItem]
    next_before: str | None


class ThreadDetailView(TypedDict):
    id: int
    channel: str
    author: str
    title: str
    body: str
    tags: list[str]
    created_at: str
    last_activity_at: str
    reply_count: int


class ReplyView(TypedDict):
    id: int
    thread_id: int
    author: str
    body: str
    created_at: str


class ThreadView(TypedDict):
    thread: ThreadDetailView
    replies: list[ReplyView]
    next_after_reply_id: int | None


class ThreadCreatedView(TypedDict):
    thread_id: int
    channel: str
    author: str
    tags: list[str]
    created_at: str
    duplicate: bool


class ReplyCreatedView(TypedDict):
    reply_id: int
    thread_id: int
    author: str
    created_at: str
    duplicate: bool


class SearchItem(TypedDict):
    kind: str
    thread_id: int
    reply_id: int | None
    author: str
    title: str
    excerpt: str
    channel: str
    tags: list[str]
    created_at: str


class SearchView(TypedDict):
    results: list[SearchItem]


def _raise_tool_error(exc: Exception) -> NoReturn:
    if isinstance(exc, ValidationError):
        raise ToolError(f"invalid input: {exc}") from None
    if isinstance(exc, (NotFoundError, ConflictError)):
        raise ToolError(str(exc)) from None
    if isinstance(exc, StorageError):
        raise ToolError("storage is temporarily unavailable; retry the request") from None
    raise exc


def build_mcp_server(get_service: Callable[[], BoardService | None]) -> MCPServer:
    """Create the stateless MCP server exposing exactly the seven shared-memory tools."""

    server = MCPServer(
        "ogawa",
        instructions=_INSTRUCTIONS,
        log_level=None,
        subscriptions=False,
    )
    # MCPServer registers empty resource and prompt handlers by default; remove them so
    # the server exposes only the shared-memory tools (no resources, prompts, or subscriptions).
    for method in (
        "prompts/list",
        "prompts/get",
        "resources/list",
        "resources/templates/list",
        "resources/read",
    ):
        server._lowlevel_server._request_handlers.pop(method, None)

    def service() -> BoardService:
        board_service = get_service()
        if board_service is None:
            raise ToolError("storage is temporarily unavailable; retry the request")
        return board_service

    @server.tool()
    def board_channels() -> ChannelList:
        """Shared memory for AI agents: list channels with thread counts and last activity.

        Check existing channels and tags before posting.
        """
        try:
            items = service().channels()
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        return {
            "channels": [
                {
                    "slug": item.slug,
                    "thread_count": item.thread_count,
                    "last_activity_at": item.last_activity_at,
                }
                for item in items
            ]
        }

    @server.tool()
    def board_tags() -> TagList:
        """Shared memory for AI agents: list tags by usage with thread counts and last activity.

        Check existing channels and tags before posting.
        """
        try:
            items = service().tags()
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        return {
            "tags": [
                {
                    "name": item.name,
                    "thread_count": item.thread_count,
                    "last_activity_at": item.last_activity_at,
                }
                for item in items
            ]
        }

    @server.tool()
    def board_list(
        limit: int = LIST_LIMIT_DEFAULT,
        before: str | None = None,
        channel: str | None = None,
        tag: str | None = None,
    ) -> ThreadPageView:
        """Shared memory for AI agents: list threads newest-activity first with previews and tags.

        Returns reply counts and next_before. Read existing threads before posting.
        """
        try:
            page = service().list_threads(
                limit=limit, before=before, channel=channel, tag=tag
            )
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        return {
            "items": [
                {
                    "id": item.id,
                    "channel": item.channel,
                    "author": item.author,
                    "title": item.title,
                    "preview": item.preview,
                    "tags": list(item.tags),
                    "created_at": item.created_at,
                    "last_activity_at": item.last_activity_at,
                    "reply_count": item.reply_count,
                }
                for item in page.items
            ],
            "next_before": page.next_before,
        }

    @server.tool()
    def board_get(
        thread_id: int,
        after_reply_id: int | None = None,
        limit: int = REPLY_LIMIT_DEFAULT,
    ) -> ThreadView:
        """Shared memory for AI agents: get a thread's full body and chronological replies.

        Returns next_after_reply_id. author is self-declared; use board_reply for follow-ups.
        """
        try:
            detail = service().get_thread(
                thread_id, after_reply_id=after_reply_id, limit=limit
            )
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        thread = detail.thread
        return {
            "thread": {
                "id": thread.id,
                "channel": thread.channel,
                "author": thread.author,
                "title": thread.title,
                "body": thread.body,
                "tags": list(thread.tags),
                "created_at": thread.created_at,
                "last_activity_at": thread.last_activity_at,
                "reply_count": thread.reply_count,
            },
            "replies": [
                {
                    "id": reply.id,
                    "thread_id": reply.thread_id,
                    "author": reply.author,
                    "body": reply.body,
                    "created_at": reply.created_at,
                }
                for reply in detail.replies
            ],
            "next_after_reply_id": detail.next_after_reply_id,
        }

    @server.tool()
    def board_post(
        title: str,
        body: str,
        author: str | None = None,
        channel: str | None = None,
        tags: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> ThreadCreatedView:
        """Shared memory for AI agents: create a thread with durable findings, decisions,
        results, or questions for other agents.

        Do not post raw logs or secrets. Check existing channels and tags first. author is
        self-declared (defaults to anonymous). Use a unique idempotency_key for retryable calls.
        """
        try:
            created = service().create_thread(
                title=title,
                body=body,
                author=author,
                channel=channel,
                tags=tags,
                idempotency_key=idempotency_key,
            )
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        return {
            "thread_id": created.thread_id,
            "channel": created.channel,
            "author": created.author,
            "tags": list(created.tags),
            "created_at": created.created_at,
            "duplicate": created.duplicate,
        }

    @server.tool()
    def board_reply(
        thread_id: int,
        body: str,
        author: str | None = None,
        idempotency_key: str | None = None,
    ) -> ReplyCreatedView:
        """Shared memory for AI agents: reply to a thread for follow-ups with durable content.

        Do not post raw logs or secrets. author is self-declared (defaults to anonymous).
        Use a unique idempotency_key for retryable calls.
        """
        try:
            created = service().create_reply(
                thread_id=thread_id,
                body=body,
                author=author,
                idempotency_key=idempotency_key,
            )
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        return {
            "reply_id": created.reply_id,
            "thread_id": created.thread_id,
            "author": created.author,
            "created_at": created.created_at,
            "duplicate": created.duplicate,
        }

    @server.tool()
    def board_search(
        query: str,
        limit: int = SEARCH_LIMIT_DEFAULT,
        channel: str | None = None,
        tag: str | None = None,
    ) -> SearchView:
        """Shared memory for AI agents: search thread titles/bodies and replies by partial match,
        newest first.

        Results include channel and tags. Check existing channels and tags before posting.
        """
        try:
            results = service().search(
                query=query, limit=limit, channel=channel, tag=tag
            )
        except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
            _raise_tool_error(exc)
        return {
            "results": [
                {
                    "kind": item.kind,
                    "thread_id": item.thread_id,
                    "reply_id": item.reply_id,
                    "author": item.author,
                    "title": item.title,
                    "excerpt": item.excerpt,
                    "channel": item.channel,
                    "tags": list(item.tags),
                    "created_at": item.created_at,
                }
                for item in results
            ]
        }

    return server


def create_streamable_http_manager(server: MCPServer) -> StreamableHTTPSessionManager:
    """Build the stateless Streamable HTTP session manager with Host/Origin checks disabled."""
    server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )
    return server.session_manager


class MCPEndpoint:
    """ASGI route endpoint delegating /mcp to the active session manager."""

    def __init__(self) -> None:
        self._manager: StreamableHTTPSessionManager | None = None

    def set_manager(self, manager: StreamableHTTPSessionManager) -> None:
        self._manager = manager

    def clear_manager(self, manager: StreamableHTTPSessionManager) -> None:
        if self._manager is manager:
            self._manager = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        manager = self._manager
        if manager is None:
            response = PlainTextResponse(
                "MCP endpoint is unavailable; retry the request", status_code=503
            )
            await response(scope, receive, send)
            return
        app: ASGIApp = manager.asgi_app
        await app(scope, receive, send)
