"""Request body size limit for the MCP Streamable HTTP endpoint."""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .mcp_server import MCP_PATH

MAX_MCP_BODY_BYTES = 1024 * 1024
_TOO_LARGE_BODY = b'{"detail":"request body too large"}\n'


def _declared_content_length_exceeds(
    headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...],
    max_bytes: int,
) -> bool:
    for key, value in headers:
        if key.lower() != b"content-length":
            continue
        try:
            length = int(value.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            continue
        if length > max_bytes:
            return True
    return False


class McpBodyLimitMiddleware:
    """Reject /mcp requests whose body exceeds max_bytes with a clean 413.

    AccessGate must wrap this middleware so disallowed peers are rejected with
    the same 403 policy before any request-body handling.
    """

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_MCP_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def _send_too_large(self, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(_TOO_LARGE_BODY)).encode("ascii")),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _TOO_LARGE_BODY})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") != MCP_PATH:
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", [])
        if _declared_content_length_exceeds(headers, self.max_bytes):
            await self._send_too_large(send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.max_bytes:
                await self._send_too_large(send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay_receive, send)
