"""Translator: Google endpoint piping via httpx MockTransport (no network)."""
import httpx
import pytest

import translator


def _transport(handler):
    return httpx.MockTransport(handler)


def _fake_google(mapping=None):
    """Handler mimicking translate_a/single dt=t: returns [[translated, source]]."""
    mapping = mapping or {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        q = ""
        for part in body.split("&"):
            if part.startswith("q="):
                import urllib.parse
                q = urllib.parse.unquote_plus(part[2:])
        translated = q
        for src, dst in mapping.items():
            translated = translated.replace(src, dst)
        return httpx.Response(200, json=[[ [translated, q, None, None, 1] ], {"lang": "zh-CN"}])

    return handler


@pytest.mark.asyncio
async def test_translate_text_joins_segments_and_maps():
    transport = _transport(_fake_google({"你好": "Hello", "世界": "World"}))
    assert await translator.translate_text("你好世界", "en", transport=transport) == "HelloWorld"


@pytest.mark.asyncio
async def test_translate_text_segments_concatenated():
    def handler(request):
        return httpx.Response(200, json=[[["Hello ", "你好"], ["brave ", "勇敢"], ["World", "世界"]],
                                         {"lang": "zh-CN"}])

    assert await translator.translate_text("你好勇敢世界", "en", transport=_transport(handler)) == \
        "Hello brave World"


@pytest.mark.asyncio
async def test_translate_text_long_text_is_chunked_and_rejoined():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        import urllib.parse
        q = ""
        for part in request.content.decode().split("&"):
            if part.startswith("q="):
                q = urllib.parse.unquote_plus(part[2:])
        return httpx.Response(200, json=[[[q.upper(), q]]])

    text = ("word " * 500).strip()  # ~2500 chars > chunk limit
    result = await translator.translate_text(text, "en", transport=_transport(handler))
    assert calls["n"] >= 2
    assert result == text.upper()


@pytest.mark.asyncio
async def test_translate_text_empty_and_http_error():
    assert await translator.translate_text("  ", "en") == "  "

    def handler(request):
        return httpx.Response(500, text="boom")

    with pytest.raises(httpx.HTTPStatusError):
        await translator.translate_text("你好", "en", transport=_transport(handler))


@pytest.mark.asyncio
async def test_translate_html_preserves_tags_and_links():
    transport = _transport(_fake_google({"你好": "Hello", "世界": "World"}))
    html = '<a href="https://m.weibo.cn/x">你好</a> 世界 <img alt="[doge]"> <b>keep</b> 123'
    out = await translator.translate_html(html, "en", transport=transport)
    assert out == '<a href="https://m.weibo.cn/x">Hello</a> World <img alt="[doge]"> <b>keep</b> 123'


@pytest.mark.asyncio
async def test_translate_html_failure_propagates_for_caller_fallback():
    def handler(request):
        return httpx.Response(503, text="down")

    with pytest.raises(httpx.HTTPStatusError):
        await translator.translate_html("<b>你好</b>", "en", transport=_transport(handler))


def test_langs_offered():
    assert translator.LANGS["en"] == "English"
    assert translator.LANGS["hi"] == "Hindi"
    assert len(translator.LANGS) >= 8
