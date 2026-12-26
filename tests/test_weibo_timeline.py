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
    # session first (profile, mobile genvisitor2 [404 in this mock], legacy genvisitor+visitor),
    # then the API pages
    assert mock.calls[:4] == ["GET m.weibo.cn/u/7453780346",
                              "POST visitor.passport.weibo.cn/visitor/genvisitor2",
                              "POST passport.weibo.com/visitor/genvisitor",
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


LOGIN_COOKIE = "SUB=_2A25login; SUBP=003login; _T_WM=wm123"


def test_parse_cookie_header_variants():
    parsed = weibo.parse_cookie_header("Cookie: SUB=a=b==; SUBP='x y'; EMPTY=; bare")
    assert parsed["SUB"] == "a=b=="          # '=' inside the value is kept
    assert parsed["SUBP"] == "x y"           # quotes stripped
    assert parsed["EMPTY"] == ""
    assert "bare" not in parsed


def test_logged_in_cookie_used_and_guest_flow_never_touches_it():
    """With WEIBO_COOKIE set, the login SUB goes to m.weibo.cn and no visitor mint overwrites it."""
    calls = []

    def handler(request):
        host, path = request.url.host, request.url.path
        calls.append(f"{request.method} {host}{path}")
        if host == "passport.weibo.com":
            return httpx.Response(200, text="cross_domain()",
                                  headers={"set-cookie": "SUB=guest; Path=/; Domain=.weibo.com"})
        if host == "m.weibo.cn" and path == "/api/container/getIndex":
            assert "SUB=_2A25login" in request.headers.get("cookie", "")
            assert request.headers.get("mweibo-pwa") == "1"
            return httpx.Response(200, json=PAGE1)
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1, cookie=LOGIN_COOKIE)
    posts = _run(go())
    assert [p.post_id for p in posts] == ["5379987788267776", "5379000000000001"]
    assert not any("passport.weibo.com" in c for c in calls)   # login session used as-is


def test_mobile_wall_falls_back_to_desktop_mymblog_with_cookie():
    """m.weibo.cn ok=-100 -> weibo.com/ajax/statuses/mymblog (data.list + pic_infos shape)."""
    desk = {"id": 5379000000000099, "bid": "Pdesk", "created_at": "Fri Dec 26",
            "text_raw": "desktop raw  text", "pic_ids": ["p1", "p2", "v1"],
            "pic_infos": {
                "p1": {"type": "pic", "largest": {"url": "https://wx1.sinaimg.cn/large/p1.jpg"}},
                "p2": {"type": "pic", "url": "https://wx1.sinaimg.cn/large/p2.jpg"},
                "v1": {"type": "video", "largest": {"url": "https://wx1.sinaimg.cn/thumb/v1.jpg"}}}}
    desk2 = {"id": "5379000000000098", "bid": "Pdesk2", "text_raw": "page two",
             "page_info": {"type": "video", "media_info": {"duration": 10}}}
    pages = []
    calls = []

    def handler(request):
        host, path = request.url.host, request.url.path
        calls.append(f"{request.method} {host}{path}")
        if host == "passport.weibo.com":
            return httpx.Response(200, text="cross_domain()")
        if host == "m.weibo.cn" and path == "/api/container/getIndex":
            return httpx.Response(200, json={"ok": -100, "msg": ""})
        if host == "weibo.com" and path == "/ajax/statuses/mymblog":
            assert "SUB=_2A25login" in request.headers.get("cookie", "")
            assert request.url.params["uid"] == "7453780346"
            pages.append((request.url.params.get("page"), request.url.params.get("since_id")))
            if request.url.params.get("page") == "1":
                return httpx.Response(200, json={"ok": 1, "data": {"list": [desk], "since_id": "CUR2"}})
            assert request.url.params.get("since_id") == "CUR2"
            return httpx.Response(200, json={"ok": 1, "data": {"list": [desk2], "since_id": ""}})
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=2, cookie=LOGIN_COOKIE)
    posts = _run(go())
    assert [p.post_id for p in posts] == ["5379000000000099", "5379000000000098"]
    assert posts[0].text_raw == "desktop raw  text"
    assert posts[0].image_urls == ["https://wx1.sinaimg.cn/large/p1.jpg",
                                   "https://wx1.sinaimg.cn/large/p2.jpg"]  # video pic_info not sent as image
    assert posts[0].has_video is True and posts[1].has_video is True
    assert pages == [("1", None), ("2", "CUR2")]
    assert not any("passport.weibo.com" in c for c in calls)   # guest flow must not overwrite login SUB


def test_guest_only_and_both_routes_fail_error_names_weibo_cookie_fix():
    """The live Koyeb failure mode: guest SUB minted, mobile still ok=-100, desktop 403."""
    mock = MockWeibo(visitor_works=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock.handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    with pytest.raises(weibo.WeiboApiError) as exc:
        _run(go())
    msg = str(exc.value)
    assert "ok=-100" in msg          # the mobile wall is visible, not hidden
    assert "WEIBO_COOKIE" in msg     # and the fix is named


def test_cookie_without_sub_fails_before_any_request():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(MockWeibo().handler)) as c:
            return await weibo.list_posts(c, "7453780346", cookie="FOO=bar; SUBP=only")
    with pytest.raises(weibo.WeiboApiError) as exc:
        _run(go())
    assert "SUB=" in str(exc.value)


def test_guest_warmup_403_still_tries_routes():
    """Profile warm-up failing (403) must not abort listing before the desktop route is tried."""
    def handler(request):
        host, path = request.url.host, request.url.path
        if host == "m.weibo.cn" and path.startswith("/u/"):
            return httpx.Response(403, text="forbidden")
        if host == "m.weibo.cn" and path == "/api/container/getIndex":
            return httpx.Response(200, json={"ok": -100, "msg": ""})
        if host == "weibo.com" and path == "/ajax/statuses/mymblog":
            desk = {"id": "5379000000000097", "bid": "Pwarm", "text_raw": "via desktop"}
            return httpx.Response(200, json={"ok": 1, "data": {"list": [desk], "since_id": ""}})
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    posts = _run(go())
    assert [p.post_id for p in posts] == ["5379000000000097"]


def test_visitor_flow_ua_matches_fingerprint_chrome_version():
    """genvisitor fp claims Chrome120; the UA must claim the same (yt-dlp derives fp from UA)."""
    mock = MockWeibo()
    seen = []
    orig = mock.handler

    def capturing(request):
        if request.url.path == "/visitor/genvisitor":
            seen.append((request.headers.get("user-agent", ""), request.content.decode()))
        return orig(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(capturing), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    _run(go())
    assert seen, "genvisitor was never called"
    ua, body = seen[0]
    import urllib.parse

    assert "Chrome/120" in ua and "Chrome120,0,0,0" in urllib.parse.unquote_plus(body)


def test_mobile_genvisitor2_mint_unlocks_latest_page_without_login():
    """Current visitor tier: genvisitor2 (mobile realm) -> SUB/SUBP -> crossdomain -> page 1 works."""
    calls = []

    def handler(request):
        host, path = request.url.host, request.url.path
        calls.append(f"{request.method} {host}{path}")
        if host == "m.weibo.cn" and path.startswith("/u/"):
            return httpx.Response(200, text="<html>profile shell</html>",
                                  headers={"set-cookie": "XSRF-TOKEN=abc; Path=/"})
        if host == "visitor.passport.weibo.cn" and path == "/visitor/genvisitor2":
            assert request.method == "POST"
            body = ('visitor_gray_callback({"retcode":20000000,"data":'
                    '{"sub":"_2A25gen2","subp":"003gen2"}})')
            return httpx.Response(200, text=body)
        if host == "visitor.passport.weibo.cn" and path == "/visitor/visitor":
            assert request.url.params.get("a") == "crossdomain"
            assert request.url.params.get("s") == "_2A25gen2"
            return httpx.Response(200, text="cross_domain()")
        if host == "passport.weibo.com":
            raise AssertionError("legacy v1 flow must not run when genvisitor2 succeeded")
        if host == "m.weibo.cn" and path == "/api/container/getIndex":
            assert "SUB=_2A25gen2" in request.headers.get("cookie", "")
            return httpx.Response(200, json=PAGE1)
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    posts = _run(go())
    assert [p.post_id for p in posts] == ["5379987788267776", "5379000000000001"]
    assert calls[0] == "GET m.weibo.cn/u/7453780346"
    assert "POST visitor.passport.weibo.cn/visitor/genvisitor2" in calls


def test_visitor_challenge_js_cookies_are_harvested():
    """Profile 302 -> visitor JS page sets document.cookie + bounces back; httpx must emulate it."""
    state = {"profile_hits": 0}
    calls = []

    def handler(request):
        host, path = request.url.host, request.url.path
        calls.append(f"{request.method} {host}{path}")
        if host == "m.weibo.cn" and path == "/u/7453780346":
            state["profile_hits"] += 1
            if state["profile_hits"] == 1:
                return httpx.Response(302, headers={
                    "location": "https://visitor.passport.weibo.cn/visitor/visitor?entry=sinawap&a=enter"})
            return httpx.Response(200, text="<html>profile</html>",
                                  headers={"set-cookie": "XSRF-TOKEN=abc; Path=/"})
        if host == "visitor.passport.weibo.cn" and path == "/visitor/visitor":
            html = ('<script>document.cookie="SUB=_2A25jsmint; path=/; domain=.weibo.cn";'
                    'document.cookie="SUBP=003jsmint; path=/; domain=.weibo.cn";'
                    'location.href="https://m.weibo.cn/u/7453780346";</script>')
            return httpx.Response(200, text=html)
        if host == "m.weibo.cn" and path == "/api/container/getIndex":
            assert "SUB=_2A25jsmint" in request.headers.get("cookie", "")
            return httpx.Response(200, json=PAGE1)
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    posts = _run(go())
    assert len(posts) == 2
    assert state["profile_hits"] == 2  # bounced back to the profile like a browser
    assert not any("genvisitor" in c or "passport.weibo.com" in c for c in calls)


def test_guest_second_page_wall_returns_latest_page_instead_of_failing():
    """Visitor tier serves page 1 only: a walled page 2 must not lose the latest posts."""
    mock = MockWeibo()
    orig = mock.handler

    def handler(request):
        if request.url.path == "/api/container/getIndex" and request.url.params.get("since_id") == "PAGE2TOKEN":
            return httpx.Response(200, json={"ok": -100, "msg": ""})
        return orig(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=5)
    posts = _run(go())
    assert [p.post_id for p in posts] == ["5379987788267776", "5379000000000001"]


def test_guest_error_hint_mentions_proxy_and_cookie():
    mock = MockWeibo(visitor_works=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock.handler), follow_redirects=True) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    with pytest.raises(weibo.WeiboApiError) as exc:
        _run(go())
    msg = str(exc.value)
    assert "/addproxy" in msg and "WEIBO_COOKIE" in msg
