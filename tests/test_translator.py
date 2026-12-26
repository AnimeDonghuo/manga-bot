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


def _q_of(request):
    import urllib.parse
    if request.method == "GET":
        return request.url.params.get("q", "")
    for part in request.content.decode().split("&"):
        if part.startswith("q="):
            return urllib.parse.unquote_plus(part[2:])
    return ""


@pytest.mark.asyncio
async def test_google_post_failure_retries_get():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(405, text="no post")
        return httpx.Response(200, json=[[["Hello", _q_of(request)]]])

    out = await translator.translate_text("你好", "en", transport=_transport(handler))
    assert out == "Hello"


@pytest.mark.asyncio
async def test_google_dead_falls_back_to_mymemory():
    def handler(request):
        if "mymemory" in str(request.url.host):
            assert request.url.params.get("langpair") == "zh|en"
            return httpx.Response(200, json={
                "responseData": {"translatedText": "Perfect World", "match": 0.9},
                "responseStatus": 200, "responseDetails": ""})
        return httpx.Response(503, text="google down")

    out = await translator.translate_text("完美世界", "en", transport=_transport(handler))
    assert out == "Perfect World"


@pytest.mark.asyncio
async def test_all_endpoints_dead_raises():
    def handler(request):
        return httpx.Response(503, text="down")

    with pytest.raises(httpx.HTTPStatusError):
        await translator.translate_text("完美世界", "en", transport=_transport(handler))


@pytest.mark.asyncio
async def test_mymemory_quota_is_an_error_not_garbage():
    def handler(request):
        if "mymemory" in str(request.url.host):
            return httpx.Response(200, json={
                "responseData": {"translatedText": "MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS"},
                "responseStatus": 403, "responseDetails": "QUOTA LIMIT EXCEEDED"})
        return httpx.Response(503, text="google down")

    with pytest.raises(translator.TranslateError):
        await translator.translate_text("完美世界", "en", transport=_transport(handler))


def test_detect_source_by_script():
    assert translator._detect_source("完美世界") == "zh"
    assert translator._detect_source("こんにちは") == "ja"
    assert translator._detect_source("안녕하세요") == "ko"
    assert translator._detect_source("Привет") == "ru"
    assert translator._detect_source("hello world") == "en"


@pytest.mark.asyncio
async def test_google_dead_falls_back_to_edge_before_mymemory():
    calls = []

    def handler(request):
        host = request.url.host
        if host == "edge.microsoft.com":
            calls.append("edge-auth")
            return httpx.Response(200, text="aaa.bbb." + "c" * 60)
        if host == "api-edge.cognitive.microsofttranslator.com":
            calls.append("edge")
            assert request.headers.get("authorization", "").startswith("Bearer ")
            assert request.url.params.get("from") == "zh-Hans"
            assert request.url.params.get("to") == "en"
            return httpx.Response(200, json=[{"translations": [{"text": "Perfect World", "to": "en"}]}])
        if "mymemory" in host:
            calls.append("mymemory")
            return httpx.Response(500, text="must not be reached")
        return httpx.Response(503, text="google down")

    out = await translator.translate_text("完美世界", "en", transport=_transport(handler))
    assert out == "Perfect World"
    assert calls == ["edge-auth", "edge"]


@pytest.mark.asyncio
async def test_repeat_translation_served_from_cache(monkeypatch):
    calls = {"n": 0}

    async def fake_google(chunk, target, *, proxy, timeout, transport):
        calls["n"] += 1
        return "Hello"

    monkeypatch.setattr(translator, "_google_chunk", fake_google)
    translator._CACHE.clear()
    try:
        assert await translator.translate_text("你好", "en") == "Hello"
        assert await translator.translate_text("你好", "en") == "Hello"
        assert calls["n"] == 1  # second call served from the in-process cache
    finally:
        translator._CACHE.clear()
