"""Timeline parsing, guest session and pagination against a mock shaped like Weibo's responses.

NOTE: responses mirror the documented shapes (gen_callback JSONP, visitor SUB cookie, container ok/data/cards).
They are NOT live captures: live Weibo was unreachable from the build sandbox.
"""
import asyncio


import httpx
import pytest

import weibo

PAGE1 = {"ok": 1, "data": {
    "cardlistInfo": {"since_id": "PAGE2TOKEN"},
    "cards": [
        {"card_type": 9, "mblog": {"id": "5379987788267776", "bid": "Pabc", "created_at": "Thu Dec 25",
                                   "text_raw": "正文 raw  \n#tag# 🎬", "text": "<a>x</a>",
                                   "page_info": {"type": "video", "object_id": "1:2"}}},
        {"card_type": 9, "mblog": {"id": "5379000000000001", "bid": "Pdef", "created_at": "Wed Dec 24",
                                   "text_raw": "two pics", "pics": [{"large": {"url": "https://wx1.sinaimg.cn/large/x.jpg"}}]}},
        {"card_type": 11},
    ]}}
PAGE2 = {"ok": 1, "data": {"cardlistInfo": {}, "cards": [
    {"card_type": 9, "mblog": {"id": "5379000000000000", "bid": "Pold", "text_raw": "old text"}}]}}


class MockWeibo:
    """Simulates: m.weibo.cn profile warm-up, passport visitor flow (sets SUB), and the container API.
    The container API answers ok=-100 unless the SUB cookie is sent, like the live API did."""

    def __init__(self, visitor_works=True):
        self.visitor_works = visitor_works
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.calls.append(f"{request.method} {host}{path}")
        if host == "m.weibo.cn" and path.startswith("/u/"):
            return httpx.Response(200, text="<html></html>", headers={"set-cookie": "XSRF-TOKEN=abc; Path=/"})
        if host == "passport.weibo.com" and path == "/visitor/genvisitor":
            body = 'gen_callback({"retcode":20000000,"data":{"tid":"TID123","new_tid":true,"confidence":100}})'
            return httpx.Response(200, text=body)
        if host == "passport.weibo.com" and path == "/visitor/visitor":
            assert request.url.params["a"] == "incarnate" and request.url.params["t"] == "TID123"
            if not self.visitor_works:
                return httpx.Response(200, text="cross_domain()")
            return httpx.Response(200, text="cross_domain()", headers={"set-cookie": "SUB=guest; Path=/; Domain=.weibo.com"})
        if host == "m.weibo.cn" and path == "/api/container/getIndex":
            assert request.headers["referer"].startswith("https://m.weibo.cn/u/")
            if "SUB" not in request.headers.get("cookie", ""):
                return httpx.Response(200, json={"ok": -100, "msg": ""})
            assert request.headers.get("x-xsrf-token") == "abc"
            page = PAGE2 if request.url.params.get("since_id") == "PAGE2TOKEN" else PAGE1
            return httpx.Response(200, json=page)
        return httpx.Response(404)


def _run(coro):
    return asyncio.run(coro)


def test_list_posts_establishes_session_then_paginates_and_keeps_text_exact():
    mock = MockWeibo()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock.handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=5)
    posts = _run(go())
    assert [p.post_id for p in posts] == ["5379987788267776", "5379000000000001", "5379000000000000"]
    assert posts[0].text_raw == "正文 raw  \n#tag# 🎬"       # not the cleaned `text` field
    assert posts[0].kind == "video" and posts[1].kind == "image" and posts[2].kind == "text"
    # session first (profile, genvisitor, visitor), then the API pages
    assert mock.calls[:3] == ["GET m.weibo.cn/u/7453780346", "POST passport.weibo.com/visitor/genvisitor",
                              "GET passport.weibo.com/visitor/visitor"]
    assert mock.calls.count("GET m.weibo.cn/api/container/getIndex") == 2


def test_expired_session_is_renewed_once_and_retried():
    """If the API answers -100 mid-run, a new visitor session is created and the page is retried."""
    mock = MockWeibo()
    state = {"n": 0}
    orig = mock.handler

    def flaky(request):
        if request.url.path == "/api/container/getIndex":
            state["n"] += 1
            if state["n"] == 1:
                # first attempt: no session cookie is sent, as after expiry
                return httpx.Response(200, json={"ok": -100, "msg": ""})
        return orig(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(flaky), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    posts = _run(go())
    assert len(posts) == 2
    assert mock.calls.count("GET passport.weibo.com/visitor/visitor") >= 2


def test_session_never_issued_is_a_visible_error():
    mock = MockWeibo(visitor_works=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock.handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    with pytest.raises(weibo.WeiboApiError) as exc:
        _run(go())
    assert "ok=-100" in str(exc.value)


def test_list_posts_respects_max_pages_and_dedupes():
    mock = MockWeibo()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock.handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    posts = _run(go())
    assert len(posts) == 2
    assert mock.calls.count("GET m.weibo.cn/api/container/getIndex") == 1


def test_non_ok_response_is_an_error_not_silent_empty():
    def handler(request):
        return httpx.Response(200, json={"ok": 0, "msg": "visitor required"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await weibo.fetch_page(c, "7453780346")
    with pytest.raises(weibo.WeiboApiError) as exc:
        _run(go())
    assert "visitor required" in str(exc.value)
