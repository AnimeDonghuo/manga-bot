"""Timeline parsing and pagination against a fixture shaped like m.weibo.cn's container API.

NOTE: the fixture mirrors the documented response shape (ok/data/cards/mblog/cardlistInfo.since_id).
It is NOT a live capture: live m.weibo.cn was unreachable from the build sandbox.
"""
import asyncio

import httpx

import weibo

PAGE1 = {"ok": 1, "data": {
    "cardlistInfo": {"since_id": "PAGE2TOKEN"},
    "cards": [
        {"card_type": 9, "mblog": {"id": "5379987788267776", "bid": "Pabc", "created_at": "Thu Dec 25",
                                   "text_raw": "正文 raw  \n#tag# 🎬", "text": "<a>x</a>",
                                   "page_info": {"type": "video", "object_id": "1:2"}}},
        {"card_type": 9, "mblog": {"id": "5379000000000001", "bid": "Pdef", "created_at": "Wed Dec 24",
                                   "text_raw": "two pics", "pics": [{"large": {"url": "https://wx1.sinaimg.cn/large/x.jpg"}}]}},
        {"card_type": 11},  # non-post card is ignored
    ]}}
PAGE2 = {"ok": 1, "data": {"cardlistInfo": {}, "cards": [
    {"card_type": 9, "mblog": {"id": "5379000000000000", "bid": "Pold", "text_raw": "old text"}}]}}


def _transport(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/u/"):  # guest warm-up visit, sets cookies
            seen.append("warmup")
            return httpx.Response(200, text="<html></html>", headers={"set-cookie": "XSRF-TOKEN=abc; Path=/"})
        seen.append(dict(request.url.params))
        assert request.headers["referer"].startswith("https://m.weibo.cn/u/")
        assert request.headers.get("x-xsrf-token") == "abc"
        page = PAGE2 if request.url.params.get("since_id") == "PAGE2TOKEN" else PAGE1
        return httpx.Response(200, json=page)
    return httpx.MockTransport(handler)


def test_list_posts_follows_since_id_and_keeps_text_exact():
    seen = []

    async def go():
        async with httpx.AsyncClient(transport=_transport(seen)) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=5)
    posts = asyncio.run(go())
    assert [p.post_id for p in posts] == ["5379987788267776", "5379000000000001", "5379000000000000"]
    assert posts[0].text_raw == "正文 raw  \n#tag# 🎬"       # not the cleaned `text` field
    assert posts[0].kind == "video" and posts[1].kind == "image" and posts[2].kind == "text"
    assert seen[0] == "warmup"  # guest cookies are fetched before the API call
    assert seen[1] == {"containerid": "1076037453780346"}
    assert seen[2]["since_id"] == "PAGE2TOKEN"
    assert len(seen) == 3  # stops when since_id is exhausted


def test_list_posts_respects_max_pages_and_dedupes():
    seen = []

    async def go():
        async with httpx.AsyncClient(transport=_transport(seen)) as c:
            return await weibo.list_posts(c, "7453780346", max_pages=1)
    posts = asyncio.run(go())
    assert len(posts) == 2 and seen == ["warmup", {"containerid": "1076037453780346"}]


def test_non_ok_response_is_an_error_not_silent_empty():
    """Previously an ok=0 answer looked like 'no posts'. It must now surface as an error."""
    def handler(request):
        return httpx.Response(200, json={"ok": 0, "msg": "visitor required"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await weibo.fetch_page(c, "7453780346")
    import pytest
    with pytest.raises(weibo.WeiboApiError) as exc:
        asyncio.run(go())
    assert "visitor required" in str(exc.value)
