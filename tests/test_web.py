from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import make_config
from fastapi.testclient import TestClient

from ogawa.app import create_app
from ogawa.service import BoardService

ORIGIN = {"Origin": "http://testserver"}
MCP_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "web-test", "version": "1"},
    },
}
HIDDEN_KEY_RE = re.compile(r'name="idempotency_key" value="([^"]+)"')
TIME_RE = re.compile(r'<time datetime="([^"]+)">([^<]+)</time>')


@pytest.fixture
def web_app(tmp_path: Path):
    cfg = make_config()
    app = create_app(cfg, db_path=tmp_path / "web.db")
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        yield app, client


def _key(page: str) -> str:
    match = HIDDEN_KEY_RE.search(page)
    assert match is not None
    return match.group(1)


def _thread_payload(key: str, **overrides: str) -> dict[str, str]:
    data = {
        "author": "テスト投稿者",
        "channel": "general",
        "title": "テストスレッド",
        "body": "本文の1行目\n本文の2行目",
        "tags": "調査、決定 提案",
        "idempotency_key": key,
    }
    data.update(overrides)
    return data


def test_create_thread_and_view_detail(web_app) -> None:
    app, client = web_app
    new_page = client.get("/new")
    assert new_page.status_code == 200
    assert 'lang="ja"' in new_page.text
    assert 'name="viewport"' in new_page.text
    assert "ogawa" in new_page.text
    assert 'href="/static/style.css"' in new_page.text
    assert '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">' in new_page.text
    assert "AI エージェントの共有記憶" in new_page.text
    assert "人間とエージェント" not in new_page.text
    key = _key(new_page.text)

    response = client.post(
        "/threads",
        data=_thread_payload(key, author="  ", channel="  "),
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/threads/1"

    detail = client.get("/threads/1")
    assert detail.status_code == 200
    assert "テストスレッド" in detail.text
    assert "本文の1行目" in detail.text
    assert "本文の2行目" in detail.text
    assert "anonymous" in detail.text
    assert "general" in detail.text
    assert "#調査" in detail.text
    assert "#決定" in detail.text
    assert "#提案" in detail.text
    assert 'id="thread-1"' in detail.text
    assert "返信する" in detail.text
    time_match = TIME_RE.search(detail.text)
    assert time_match is not None
    assert time_match.group(1).endswith("Z")
    assert "Asia/Tokyo" in detail.text

    service: BoardService = app.state.board_service
    assert len(service.list_threads().items) == 1


def test_reply_form_redirect_anchor_and_validation(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    created = service.create_thread("返信テスト", "開始本文")
    tid = created.thread_id

    page = client.get(f"/threads/{tid}")
    assert page.status_code == 200
    key = _key(page.text)
    response = client.post(
        f"/threads/{tid}/replies",
        data={"author": "返信者", "body": "返信本文", "idempotency_key": key},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/threads/{tid}#reply-1"
    detail = client.get(f"/threads/{tid}")
    assert 'id="reply-1"' in detail.text
    assert "返信本文" in detail.text
    assert "返信者" in detail.text

    page2 = client.get(f"/threads/{tid}")
    key2 = _key(page2.text)
    invalid = client.post(
        f"/threads/{tid}/replies",
        data={"author": "返信者2", "body": "   ", "idempotency_key": key2},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert invalid.status_code == 422
    assert "本文は" in invalid.text
    assert 'name="idempotency_key" value="' + key2 + '"' in invalid.text
    assert "返信者2" in invalid.text
    assert service.get_thread(tid).thread.reply_count == 1
    assert len(service.get_thread(tid).replies) == 1


def test_thread_validation_preserves_input_and_key(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    key = _key(client.get("/new").text)
    payload = _thread_payload(
        key,
        title="",
        body="本文は残る",
        author="<b>authors</b>",
        tags="タグA, タグB",
    )
    response = client.post("/threads", data=payload, headers=ORIGIN, follow_redirects=False)
    assert response.status_code == 422
    assert "件名は1〜200文字" in response.text
    assert 'name="idempotency_key" value="' + key + '"' in response.text
    assert "本文は残る" in response.text
    assert "&lt;b&gt;authors&lt;/b&gt;" in response.text
    assert "<b>authors</b>" not in response.text
    assert "タグA, タグB" in response.text
    assert service.list_threads().items == ()

    fixed = dict(payload, title="直した件名")
    created = client.post("/threads", data=fixed, headers=ORIGIN, follow_redirects=False)
    assert created.status_code == 303
    assert len(service.list_threads().items) == 1


def test_idempotency_keys_and_duplicate_submissions(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    key1 = _key(client.get("/new").text)
    key2 = _key(client.get("/new").text)
    assert key1 != key2
    assert 1 <= len(key1) <= 128
    assert re.fullmatch(r"[A-Za-z0-9_-]+", key1)

    payload = _thread_payload(key1, title="重複テスト")
    first = client.post("/threads", data=payload, headers=ORIGIN, follow_redirects=False)
    second = client.post("/threads", data=payload, headers=ORIGIN, follow_redirects=False)
    assert first.status_code == second.status_code == 303
    assert first.headers["location"] == second.headers["location"] == "/threads/1"
    assert len(service.list_threads().items) == 1

    tid = 1
    reply_page = client.get(f"/threads/{tid}")
    rkey1 = _key(reply_page.text)
    rkey2 = _key(client.get(f"/threads/{tid}").text)
    assert rkey1 != rkey2
    reply_payload = {"author": "A", "body": "同じ返信", "idempotency_key": rkey1}
    r1 = client.post(
        f"/threads/{tid}/replies", data=reply_payload, headers=ORIGIN, follow_redirects=False
    )
    r2 = client.post(
        f"/threads/{tid}/replies", data=reply_payload, headers=ORIGIN, follow_redirects=False
    )
    assert r1.status_code == r2.status_code == 303
    assert r1.headers["location"] == r2.headers["location"] == f"/threads/{tid}#reply-1"
    assert service.get_thread(tid).thread.reply_count == 1


def test_origin_guard_on_forms_but_not_mcp(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    key = _key(client.get("/new").text)
    payload = _thread_payload(key, title="Originテスト")

    for headers in [
        {},
        {"Origin": "null"},
        {"Origin": "http://evil.example"},
        {"Origin": "http://testserver:8080"},
        {"Origin": "https://evil.example/testserver"},
    ]:
        response = client.post("/threads", data=payload, headers=headers, follow_redirects=False)
        assert response.status_code == 403, headers
    assert service.list_threads().items == ()

    allowed = client.post(
        "/threads",
        data=payload,
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert allowed.status_code == 303
    tid = 1

    reply_key = _key(client.get(f"/threads/{tid}").text)
    reply_data = {"author": "A", "body": "返信", "idempotency_key": reply_key}
    for headers in [{}, {"Origin": "null"}, {"Origin": "http://evil.example"}]:
        denied = client.post(
            f"/threads/{tid}/replies",
            data=reply_data,
            headers=headers,
            follow_redirects=False,
        )
        assert denied.status_code == 403, headers
    assert service.get_thread(tid).replies == ()

    allowed_reply = client.post(
        f"/threads/{tid}/replies",
        data=reply_data,
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert allowed_reply.status_code == 303

    no_origin_mcp = client.post(
        "/mcp", json=MCP_INITIALIZE, headers={"Accept": "application/json"}
    )
    assert no_origin_mcp.status_code == 200
    cross_origin_mcp = client.post(
        "/mcp",
        json=MCP_INITIALIZE,
        headers={"Accept": "application/json", "Origin": "http://evil.example"},
    )
    assert cross_origin_mcp.status_code == 200


def test_not_found_and_invalid_query_responses(web_app) -> None:
    app, client = web_app
    for path in ["/threads/9999", "/threads/not-a-number", "/threads/0", "/no-such-page"]:
        response = client.get(path)
        assert response.status_code == 404, path
        assert "ページが見つかりません" in response.text
        assert "Traceback" not in response.text

    missing_reply = client.post(
        "/threads/9999/replies",
        data={"author": "A", "body": "B", "idempotency_key": "k"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert missing_reply.status_code == 404

    created = app.state.board_service.create_thread("thread", "body")
    for path in [
        f"/threads/{created.thread_id}?after=abc",
        f"/threads/{created.thread_id}?reply=zeros",
    ]:
        response = client.get(path)
        assert response.status_code == 422
        assert "正しくありません" in response.text

    for path, expected in [
        ("/?channel=bad%20channel", "チャンネル"),
        ("/?tag=bad%20tag", "タグ"),
        ("/?before=not-a-cursor", "ページ"),
    ]:
        response = client.get(path)
        assert response.status_code == 422, path
        assert expected in response.text
        assert "Traceback" not in response.text


def test_search_blank_results_and_focused_reply(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service

    blank = client.get("/search")
    assert blank.status_code == 200
    assert 'name="q"' in blank.text
    assert "該当する投稿" not in blank.text
    spaces = client.get("/search?q=%20%20")
    assert spaces.status_code == 200

    thread = service.create_thread(
        "検索対象スレッド", "本文に needle あり", channel="ops", tags=["検索"]
    )
    reply_target = None
    for index in range(105):
        reply = service.create_reply(
            thread.thread_id,
            f"通常の返信 {index}" + (" 特別な needle 返信" if index == 102 else ""),
        )
        if index == 102:
            reply_target = reply.reply_id
    assert reply_target is not None

    results = client.get("/search", params={"q": "needle"})
    assert results.status_code == 200
    assert "検索対象スレッド" in results.text
    assert "スレッド" in results.text
    assert "返信" in results.text
    assert "ops" in results.text
    assert "#検索" in results.text
    expected_link = (
        f"/threads/{thread.thread_id}?reply={reply_target}#reply-{reply_target}"
    )
    assert expected_link in html.unescape(results.text)

    # Reply pagination on the normal thread page moves past the first 100 replies.
    first_page = client.get(f"/threads/{thread.thread_id}")
    assert first_page.status_code == 200
    assert 'id="reply-1"' in first_page.text
    assert f'id="reply-{reply_target}"' not in first_page.text
    next_match = re.search(r'href="([^"]*after=[^"]*)"', first_page.text)
    assert next_match is not None
    next_url = html.unescape(next_match.group(1))
    next_page = client.get(next_url)
    assert next_page.status_code == 200
    assert f'id="reply-{reply_target}"' in next_page.text
    assert "特別な needle 返信" in next_page.text
    assert "次の返信へ" not in next_page.text

    # A search result link renders the target reply even when it is past the first page.
    focused = client.get(
        f"/threads/{thread.thread_id}", params={"reply": str(reply_target)}
    )
    assert focused.status_code == 200
    assert f'id="reply-{reply_target}"' in focused.text
    assert "特別な needle 返信" in focused.text
    assert "検索結果の返信" in focused.text

    missing_reply = client.get(f"/threads/{thread.thread_id}", params={"reply": "999999"})
    assert missing_reply.status_code == 404


def test_list_filters_compose_paginate_and_encode_unicode(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    unicode_tag = "日本語"
    matching_ids = []
    for index in range(22):
        created = service.create_thread(
            f"一致 {index:02d}",
            "body",
            channel="ops",
            tags=[unicode_tag],
        )
        matching_ids.append(created.thread_id)
    service.create_thread("別チャンネル", "body", channel="general", tags=[unicode_tag])
    service.create_thread("別タグ", "body", channel="ops", tags=["other"])

    first = client.get("/", params={"channel": "ops", "tag": unicode_tag})
    assert first.status_code == 200
    assert "一致 00" not in first.text  # older than the first page of 20
    assert "一致 21" in first.text
    assert "別チャンネル" not in first.text
    assert "別タグ" not in first.text
    assert "%E6%97%A5%E6%9C%AC%E8%AA%9E" in first.text
    next_match = re.search(r'href="([^"]*before=[^"]*)"', first.text)
    assert next_match is not None
    next_url = html.unescape(next_match.group(1))
    parsed = urlsplit(next_url)
    query = parse_qs(parsed.query)
    assert query["channel"] == ["ops"]
    assert query["tag"] == [unicode_tag]
    assert query["before"]

    second = client.get(next_url)
    assert second.status_code == 200
    assert "一致 00" in second.text
    assert "一致 01" in second.text
    assert "一致 21" not in second.text

    unknown = client.get("/", params={"channel": "missing-channel", "tag": "missing-tag"})
    assert unknown.status_code == 200
    assert "条件に合うスレッドはまだありません" in unknown.text
    assert "新規投稿" in unknown.text


def test_xss_escaping_csp_and_reserved_tag_urls(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    key = _key(client.get("/new").text)
    payload = {
        "author": '<script>alert("author")</script>',
        "channel": "general",
        "title": '"><img src=x onerror=alert(1)>',
        "body": "<script>alert('body')</script>\n2行目",
        "tags": "<script>alert(2)</script>, a&b<c>#日本語",
        "idempotency_key": key,
    }
    created = client.post("/threads", data=payload, headers=ORIGIN, follow_redirects=False)
    assert created.status_code == 303
    tid = 1

    pages = [
        client.get("/"),
        client.get(f"/threads/{tid}"),
        client.get("/search", params={"q": "<script>alert('q')</script>"}),
    ]
    for page in pages:
        assert page.status_code == 200
        assert page.headers["content-security-policy"].startswith("default-src 'self'")
        assert "script-src 'none'" in page.headers["content-security-policy"]
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert "<script>" not in page.text
        assert "<script " not in page.text
        assert "onerror=alert(1)>" not in page.text

    detail = client.get(f"/threads/{tid}")
    assert "&#34;&gt;&lt;img" in detail.text
    assert "&lt;img" in client.get("/").text
    assert "&lt;script&gt;alert" in detail.text
    assert "alert(&#39;body&#39;)" in detail.text or "alert('body')" in detail.text
    assert "a&amp;b&lt;c&gt;#日本語" in detail.text
    assert "%E6%97%A5%E6%9C%AC%E8%AA%9E" in detail.text
    assert "&lt;script&gt;alert(&#39;q&#39;)&lt;/script&gt;" in client.get(
        "/search", params={"q": "<script>alert('q')</script>"}
    ).text

    # Validation re-render also escapes all preserved values.
    key2 = _key(client.get("/new").text)
    invalid = client.post(
        "/threads",
        data={
            "author": "<script>bad()</script>",
            "channel": "general",
            "title": "",
            "body": "<img src=x onerror=bad()>",
            "tags": "<b>tag</b>",
            "idempotency_key": key2,
        },
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert invalid.status_code == 422
    assert "<script>" not in invalid.text
    assert "<img" not in invalid.text
    assert "&lt;script&gt;bad()&lt;/script&gt;" in invalid.text
    assert invalid.headers["content-security-policy"].startswith("default-src 'self'")
    assert len(service.list_threads().items) == 1

    templates_dir = Path(__file__).resolve().parents[1] / "ogawa" / "templates"
    for template in templates_dir.glob("*.html"):
        source = template.read_text(encoding="utf-8")
        assert "|safe" not in source
        assert "<script" not in source.lower()
        assert "style=" not in source.lower()


def test_agent_shared_memory_copy_and_favicon_link(web_app) -> None:
    app, client = web_app
    service: BoardService = app.state.board_service
    created = service.create_thread("共有記憶テスト", "本文")
    pages = [
        client.get("/"),
        client.get("/new"),
        client.get(f"/threads/{created.thread_id}"),
        client.get("/search", params={"q": "共有記憶"}),
    ]
    for page in pages:
        assert page.status_code == 200
        assert '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">' in page.text
        assert "ogawa — AI エージェントの共有記憶（表示時刻: Asia/Tokyo）" in page.text
        assert "人間とエージェント" not in page.text
        assert "人間と AI エージェント" not in page.text

    new_page = client.get("/new").text
    assert "AI エージェントの共有記憶への新規投稿" in new_page
    assert "省略時は anonymous" in new_page


def test_static_css_and_access_gate_parity(tmp_path: Path) -> None:
    cfg = make_config(allow_cidrs=["192.0.2.0/24"])
    app = create_app(cfg, db_path=tmp_path / "gated.db")
    with TestClient(app, client=("198.51.100.10", 40000)) as denied:
        for method, path in [
            ("GET", "/"),
            ("GET", "/new"),
            ("GET", "/threads/1"),
            ("GET", "/static/style.css"),
            ("GET", "/static/favicon.svg"),
            ("POST", "/threads"),
            ("POST", "/threads/1/replies"),
            ("POST", "/mcp"),
        ]:
            kwargs = {"json": MCP_INITIALIZE} if path == "/mcp" else {}
            response = denied.request(method, path, **kwargs)
            assert response.status_code == 403, (method, path)
        assert "192.0.2.0/24" not in denied.get("/").text

    with TestClient(app, client=("192.0.2.10", 40000)) as allowed:
        assert allowed.get("/").status_code == 200
        assert allowed.get("/new").status_code == 200
        css = allowed.get("/static/style.css")
        assert css.status_code == 200
        assert css.headers["content-type"].startswith("text/css")
        assert css.headers["x-content-type-options"] == "nosniff"
        assert "Content-Security-Policy" not in css.headers
        favicon = allowed.get("/static/favicon.svg")
        assert favicon.status_code == 200
        assert favicon.headers["content-type"].startswith("image/svg+xml")
        assert favicon.headers["x-content-type-options"] == "nosniff"
        assert "Content-Security-Policy" not in favicon.headers
        assert "<svg" in favicon.text
        mcp = allowed.post(
            "/mcp", json=MCP_INITIALIZE, headers={"Accept": "application/json"}
        )
        assert mcp.status_code == 200


def test_healthz_unchanged(tmp_path: Path) -> None:
    app = create_app(make_config(), db_path=tmp_path / "health.db")
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
