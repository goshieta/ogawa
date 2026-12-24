"""Server-rendered Web UI routes for ogawa."""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Config
from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .models import Reply, SearchResult, ThreadPage, ThreadWithReplies
from .service import (
    DEFAULT_CHANNEL,
    LIST_LIMIT_DEFAULT,
    SEARCH_LIMIT_MAX,
    BoardService,
    normalize_channel,
    normalize_tag,
)
from .timeutil import format_local_time

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

CSP_POLICY = (
    "default-src 'self'; style-src 'self'; script-src 'none'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
HTML_SECURITY_HEADERS = {
    "Content-Security-Policy": CSP_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

_TAG_SPLIT_RE = re.compile(r"[,、，\s]+")
_DIGITS_RE = re.compile(r"[0-9]+")

_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(enabled_extensions=("html", "htm", "xml"), default=True),
)


def _query_url(path: str, **params: object) -> str:
    pairs = [
        (key, str(value))
        for key, value in params.items()
        if value is not None and str(value) != ""
    ]
    if not pairs:
        return path
    return f"{path}?{urlencode(pairs)}"


_env.globals["query_url"] = _query_url
_env.globals["format_time"] = format_local_time


class SecurityHeadersMiddleware:
    """Attach conservative browser hardening headers to responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "x-content-type-options" not in headers:
                    headers["x-content-type-options"] = "nosniff"
                if "referrer-policy" not in headers:
                    headers["referrer-policy"] = "no-referrer"
                content_type = headers.get("content-type", "")
                if content_type.startswith("text/html"):
                    if "content-security-policy" not in headers:
                        headers["content-security-policy"] = CSP_POLICY
                    if "x-frame-options" not in headers:
                        headers["x-frame-options"] = "DENY"
            await send(message)

        await self.app(scope, receive, send_wrapper)


def _render(
    request: Request,
    template_name: str,
    context: dict[str, Any],
    *,
    status_code: int = 200,
) -> HTMLResponse:
    config: Config = request.app.state.config
    base_context: dict[str, Any] = {
        "timezone": config.server.timezone,
        "current_path": request.url.path,
    }
    base_context.update(context)
    html = _env.get_template(template_name).render(**base_context)
    return HTMLResponse(
        content=html,
        status_code=status_code,
        headers=HTML_SECURITY_HEADERS,
    )


_ERROR_DEFAULTS: dict[int, tuple[str, str]] = {
    400: ("リクエストが不正です", "送信内容を確認してください。"),
    403: ("アクセスできません", "この操作は許可されていません。"),
    404: ("ページが見つかりません", "指定されたページまたは投稿は存在しません。"),
    405: ("この操作はできません", "この URL ではその操作を利用できません。"),
    409: (
        "投稿が競合しました",
        "同じ投稿キーで別の内容が送信されました。ページを更新して再度お試しください。",
    ),
    422: ("入力内容を確認してください", "入力された内容に誤りがあります。"),
    500: ("サーバーエラー", "処理中にエラーが発生しました。時間をおいて再度お試しください。"),
    503: (
        "一時的に利用できません",
        "保存処理を完了できませんでした。時間をおいて再度お試しください。",
    ),
}


def error_response(
    request: Request,
    status_code: int,
    title: str | None = None,
    message: str | None = None,
) -> HTMLResponse:
    default_title, default_message = _ERROR_DEFAULTS.get(
        status_code, ("エラー", "処理を完了できませんでした。")
    )
    return _render(
        request,
        "error.html",
        {
            "status_code": status_code,
            "title": title or default_title,
            "message": message or default_message,
        },
        status_code=status_code,
    )


def _validation_message(exc: ValidationError, fallback: str) -> str:
    text = str(exc)
    if text.startswith("author"):
        return "投稿者名は48文字以内で、制御文字を含まないようにしてください。"
    if text.startswith("title"):
        return "件名は1〜200文字で入力してください。"
    if text.startswith("body"):
        return "本文は1〜65536文字で入力してください。"
    if text.startswith("channel") or "channel filter" in text:
        return "チャンネルは英小文字・数字・ハイフン・アンダースコアで1〜32文字にしてください。"
    if text.startswith("at most") or "tag" in text:
        return "タグは最大10個、各1〜32文字で、空白・カンマ・制御文字は使えません。"
    if text.startswith("idempotency_key"):
        return "投稿キーが正しくありません。ページを読み込み直してください。"
    if text.startswith("query"):
        return "検索語は1〜1000文字で入力してください。"
    if "cursor" in text:
        return "ページ指定が正しくありません。一覧を読み込み直してください。"
    if text.startswith("limit"):
        return "件数の指定が不正です。"
    if text.startswith(("thread_id", "reply_id", "after_reply_id")):
        return "投稿の指定が正しくありません。"
    return fallback


def _get_service(request: Request) -> BoardService | None:
    return request.app.state.board_service


def _parse_positive_id(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    if _DIGITS_RE.fullmatch(raw) is None:
        raise ValidationError("invalid id")
    value = int(raw)
    if value < 1:
        raise ValidationError("invalid id")
    return value


def _parse_tags_input(raw: str) -> list[str]:
    return [part for part in _TAG_SPLIT_RE.split(raw) if part]


def _generate_idempotency_key() -> str:
    return secrets.token_urlsafe(32)


def _safe_channels(service: BoardService | None) -> tuple[Any, ...]:
    if service is None:
        return ()
    try:
        return service.channels()
    except StorageError:
        return ()


def _same_origin(request: Request) -> bool:
    origins = request.headers.getlist("origin")
    if len(origins) != 1:
        return False
    origin = origins[0]
    if not origin or origin == "null" or any(char.isspace() for char in origin):
        return False
    try:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path != "" or parsed.query or parsed.fragment:
            return False
        origin_host = parsed.hostname
        origin_port = parsed.port
    except ValueError:
        return False
    if origin_host is None:
        return False

    host_header = request.headers.get("host")
    if not host_header or any(char.isspace() for char in host_header):
        return False
    if "/" in host_header or "@" in host_header or "\\" in host_header:
        return False
    try:
        host_parsed = urlsplit(f"//{host_header}")
        host_host = host_parsed.hostname
        host_port = host_parsed.port
    except ValueError:
        return False
    if host_host is None or host_parsed.username is not None or host_parsed.password is not None:
        return False
    if origin_host.casefold() != host_host.casefold():
        return False

    default_port = 443 if parsed.scheme == "https" else 80
    if host_port is not None:
        effective_origin_port = origin_port if origin_port is not None else default_port
        return host_port == effective_origin_port
    if origin_port is not None:
        return origin_port == default_port
    return True


def _require_same_origin(request: Request) -> HTMLResponse | None:
    if _same_origin(request):
        return None
    return error_response(
        request,
        403,
        "投稿できません",
        "このフォームは同じサイトから送信してください。",
    )


async def _read_form(request: Request) -> dict[str, str]:
    try:
        form = await request.form()
    except Exception:
        return {}
    values: dict[str, str] = {}
    for name in ("author", "channel", "title", "body", "tags", "idempotency_key"):
        value = form.get(name)
        if isinstance(value, str):
            values[name] = value
    return values


router = APIRouter()
root_router = APIRouter()


@root_router.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    service = _get_service(request)
    if service is None:
        return error_response(request, 503)

    raw_channel = request.query_params.get("channel")
    raw_tag = request.query_params.get("tag")
    raw_before = request.query_params.get("before")

    active_channel: str | None = None
    active_tag: str | None = None
    page = ThreadPage(items=(), next_before=None)
    error: str | None = None
    try:
        if raw_channel is not None and raw_channel.strip() != "":
            active_channel = normalize_channel(raw_channel)
        if raw_tag is not None and raw_tag.strip() != "":
            active_tag = normalize_tag(raw_tag)
        page = service.list_threads(
            limit=LIST_LIMIT_DEFAULT,
            before=raw_before if raw_before not in (None, "") else None,
            channel=raw_channel,
            tag=raw_tag,
        )
    except ValidationError as exc:
        error = _validation_message(
            exc, "絞り込み条件またはページ指定が正しくありません。"
        )
    except StorageError:
        return error_response(request, 503)

    channels = _safe_channels(service)
    context = {
        "threads": page,
        "channels": channels,
        "total_count": sum(channel.thread_count for channel in channels),
        "active_channel": active_channel,
        "active_tag": active_tag,
        "raw_channel": raw_channel,
        "raw_tag": raw_tag,
        "has_before": bool(raw_before),
        "error": error,
    }
    return _render(request, "index.html", context, status_code=422 if error else 200)


@router.get("/new", response_class=HTMLResponse)
def new_thread(request: Request) -> HTMLResponse:
    service = _get_service(request)
    channels = _safe_channels(service)
    requested_channel = request.query_params.get("channel")
    channel_value = requested_channel if requested_channel else DEFAULT_CHANNEL
    form = {
        "author": "",
        "channel": channel_value,
        "title": "",
        "body": "",
        "tags": "",
        "idempotency_key": _generate_idempotency_key(),
    }
    return _render(
        request,
        "new_thread.html",
        {"form": form, "channels": channels, "error": None},
    )


@router.post("/threads", response_model=None)
async def create_thread(request: Request) -> HTMLResponse | RedirectResponse:
    origin_error = _require_same_origin(request)
    if origin_error is not None:
        return origin_error

    form_values = await _read_form(request)
    key = form_values.get("idempotency_key", "")
    form = {
        "author": form_values.get("author", ""),
        "channel": form_values.get("channel", ""),
        "title": form_values.get("title", ""),
        "body": form_values.get("body", ""),
        "tags": form_values.get("tags", ""),
        "idempotency_key": key if key else _generate_idempotency_key(),
    }

    service = _get_service(request)
    if service is None:
        return error_response(request, 503)

    try:
        result = await run_in_threadpool(
            service.create_thread,
            title=form["title"],
            body=form["body"],
            author=form["author"],
            channel=form["channel"],
            tags=_parse_tags_input(form["tags"]),
            idempotency_key=key or None,
        )
    except ValidationError as exc:
        return _render(
            request,
            "new_thread.html",
            {
                "form": form,
                "channels": _safe_channels(service),
                "error": _validation_message(exc, "入力内容を確認してください。"),
            },
            status_code=422,
        )
    except ConflictError:
        return error_response(
            request,
            409,
            "投稿が競合しました",
            "同じ投稿キーで別の内容が送信されました。もう一度新しいフォームから投稿してください。",
        )
    except StorageError:
        return error_response(request, 503)
    return RedirectResponse(url=f"/threads/{result.thread_id}", status_code=303)


@router.get("/threads/{thread_id}", response_class=HTMLResponse)
def thread_detail(thread_id: str, request: Request) -> HTMLResponse:
    try:
        tid = _parse_positive_id(thread_id)
    except ValidationError:
        return error_response(request, 404)
    if tid is None:
        return error_response(request, 404)

    service = _get_service(request)
    if service is None:
        return error_response(request, 503)

    raw_after = request.query_params.get("after")
    raw_reply = request.query_params.get("reply")
    try:
        after_id = _parse_positive_id(raw_after)
        focused_id = _parse_positive_id(raw_reply)
    except ValidationError:
        return error_response(
            request,
            422,
            "ページ指定が正しくありません",
            "返信のページ指定または参照先を確認してください。",
        )

    focused_reply: Reply | None = None
    if focused_id is not None:
        try:
            focused_reply = service.get_reply(focused_id)
        except NotFoundError:
            return error_response(request, 404)
        except ValidationError:
            return error_response(request, 422)
        except StorageError:
            return error_response(request, 503)
        if focused_reply.thread_id != tid:
            return error_response(request, 404)

    try:
        detail: ThreadWithReplies = service.get_thread(
            tid, after_reply_id=after_id
        )
    except NotFoundError:
        return error_response(request, 404)
    except ValidationError as exc:
        return error_response(
            request,
            422,
            "ページ指定が正しくありません",
            _validation_message(exc, "返信のページ指定を確認してください。"),
        )
    except StorageError:
        return error_response(request, 503)

    reply_ids = {reply.id for reply in detail.replies}
    focused_in_page = focused_reply is not None and focused_reply.id in reply_ids
    context = {
        "detail": detail,
        "thread": detail.thread,
        "replies": detail.replies,
        "focused_reply": None if focused_in_page else focused_reply,
        "focused_reply_id": focused_reply.id if focused_reply is not None else None,
        "focused_in_page": focused_in_page,
        "after": after_id,
        "reply_form": {
            "author": "",
            "body": "",
            "idempotency_key": _generate_idempotency_key(),
        },
        "reply_error": None,
        "next_url": _query_url(
            f"/threads/{tid}",
            after=detail.next_after_reply_id,
            reply=focused_id,
        )
        if detail.next_after_reply_id is not None
        else None,
    }
    return _render(request, "thread.html", context)


@router.post("/threads/{thread_id}/replies", response_model=None)
async def create_reply(thread_id: str, request: Request) -> HTMLResponse | RedirectResponse:
    origin_error = _require_same_origin(request)
    if origin_error is not None:
        return origin_error

    try:
        tid = _parse_positive_id(thread_id)
    except ValidationError:
        return error_response(request, 404)
    if tid is None:
        return error_response(request, 404)

    form_values = await _read_form(request)
    key = form_values.get("idempotency_key", "")
    reply_form = {
        "author": form_values.get("author", ""),
        "body": form_values.get("body", ""),
        "idempotency_key": key if key else _generate_idempotency_key(),
    }

    service = _get_service(request)
    if service is None:
        return error_response(request, 503)

    try:
        result = await run_in_threadpool(
            service.create_reply,
            thread_id=tid,
            body=reply_form["body"],
            author=reply_form["author"],
            idempotency_key=key or None,
        )
    except ValidationError as exc:
        try:
            detail = await run_in_threadpool(service.get_thread, tid)
        except NotFoundError:
            return error_response(request, 404)
        except ValidationError:
            return error_response(request, 422)
        except StorageError:
            return error_response(request, 503)
        context = {
            "detail": detail,
            "thread": detail.thread,
            "replies": detail.replies,
            "focused_reply": None,
            "focused_reply_id": None,
            "focused_in_page": False,
            "after": None,
            "reply_form": reply_form,
            "reply_error": _validation_message(exc, "入力内容を確認してください。"),
            "next_url": _query_url(
                f"/threads/{tid}", after=detail.next_after_reply_id
            )
            if detail.next_after_reply_id is not None
            else None,
        }
        return _render(request, "thread.html", context, status_code=422)
    except NotFoundError:
        return error_response(request, 404)
    except ConflictError:
        return error_response(
            request,
            409,
            "返信が競合しました",
            "同じ投稿キーで別の内容が送信されました。もう一度新しいフォームから返信してください。",
        )
    except StorageError:
        return error_response(request, 503)
    return RedirectResponse(
        url=f"/threads/{tid}#reply-{result.reply_id}", status_code=303
    )


@router.get("/search", response_class=HTMLResponse)
def search(request: Request) -> HTMLResponse:
    service = _get_service(request)
    if service is None:
        return error_response(request, 503)

    raw_query = request.query_params.get("q")
    query_value = raw_query or ""
    results: tuple[SearchResult, ...] = ()
    error: str | None = None
    searched = False
    if raw_query is not None and raw_query.strip() != "":
        searched = True
        try:
            results = service.search(
                raw_query, limit=SEARCH_LIMIT_MAX
            )
        except ValidationError as exc:
            error = _validation_message(exc, "検索語を確認してください。")
        except StorageError:
            return error_response(request, 503)

    context = {
        "query": query_value,
        "results": results,
        "error": error,
        "searched": searched,
        "search_limit": SEARCH_LIMIT_MAX,
    }
    return _render(request, "search.html", context, status_code=422 if error else 200)
