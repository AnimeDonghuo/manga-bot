"""Post-format fixes: clean text with embedded links, [720p] video captions with the
original post text, and a readable leech-bot-style /status."""
import asyncio
import os

import mongomock
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import store as st
import weibo
import worker as wk
from bot import CommandRouter, Context
from conftest import needs_ffmpeg
from proxy_pool import ProxySelector
from store import Store
from telegram_api import TelegramClient
from test_worker import FakeTg, FakeUploader, _fake_video_world, run

TOKEN = "123456789:AAFakeTokenForTestingOnly_abcdefghijk"

# Shape of the mobile-API posts that used to dump raw markup into the channel.
SCREENSHOT_HTML = (
    '<a href="https://m.weibo.cn/search?containerid=x%26q%3D%23t%23"><span class="url-text">#话题#</span></a> '
    '全新片尾曲已经上线啦 '
    '<a href="https://video.weibo.com/show?fid=1034:5380364613648431"><span class="url-icon">'
    '<img src="https://h5.sinaimg.cn/upload/x.png"></span><span class="url-text">官微的微博视频</span></a> '
    '快来听 <img alt="[doge]" src="https://face.t.sinajs.cn/doge.jpg">'
)


# --------------------------------------------------------------------- conversion

def test_html_post_text_becomes_clean_telegram_html_with_embedded_links():
    out = weibo.html_to_telegram_html(SCREENSHOT_HTML)
    assert '<a href="https://m.weibo.cn/search?containerid=x%26q%3D%23t%23">#话题#</a>' in out
    assert '<a href="https://video.weibo.com/show?fid=1034:5380364613648431">官微的微博视频</a>' in out
    assert "[doge]" in out
    for junk in ("<span", "class=", "<img", "sinaimg", "url-text"):
        assert junk not in out


def test_parse_mblog_html_fallback_marks_parse_mode():
    post = weibo.parse_mblog({"id": 5, "text": SCREENSHOT_HTML}, "7453780346")
    assert post.text_parse_mode == "HTML"
    assert post.text_raw.startswith('<a href="https://m.weibo.cn/search?')
    assert "<span" not in post.text_raw


def test_parse_mblog_text_raw_stays_exact_plain():
    post = weibo.parse_mblog({"id": 5, "text": "<b>html</b>", "text_raw": "exact  text\n\n🎬"}, "7453780346")
    assert post.text_raw == "exact  text\n\n🎬"
    assert post.text_parse_mode is None


def test_split_and_truncate_keep_tags_balanced():
    html_text = weibo.html_to_telegram_html(SCREENSHOT_HTML) * 100
    chunks = weibo.split_telegram_html(html_text, limit=120)
    assert len(chunks) > 5
    for chunk in chunks:
        assert weibo.utf16_len(chunk) <= 120
        assert chunk.count("<a ") == chunk.count("</a>"), chunk
        assert "<span" not in chunk
    short = weibo.truncate_telegram_html(html_text, 100)
    assert weibo.utf16_len(short) <= 100
    assert short.count("<a ") == short.count("</a>")
    assert "…" in short


def test_plain_text_helpers():
    assert weibo.html_to_plain_text(SCREENSHOT_HTML).startswith("#话题# 全新片尾曲已经上线啦 官微的微博视频")
    assert weibo.truncate_plain("abcdef", 10) == "abcdef"
    assert weibo.utf16_len(weibo.truncate_plain("🎬" * 50, 10)) <= 10


def test_save_post_duplicate_refreshes_text_and_parse_mode():
    store = Store(mongomock.MongoClient()["db"])
    store.ensure_indexes()
    plain = weibo.Post(post_id="9", bid="b9", uid="7453780346", created_at="", text_raw="<a>x</a>")
    assert store.save_post(plain) is True
    fixed = weibo.Post(post_id="9", bid="b9", uid="7453780346", created_at="",
                       text_raw=weibo.html_to_telegram_html(SCREENSHOT_HTML), text_parse_mode="HTML")
    assert store.save_post(fixed) is False
    stored = store.get_post("7453780346", "9")
    assert stored["text_parse_mode"] == "HTML"
    assert "<span" not in stored["text_raw"]


# ------------------------------------------------------------------ worker sending

@pytest.fixture
def world(tmp_path):
    store = Store(mongomock.MongoClient()["pipe"])
    store.ensure_indexes()
    deps = wk.Deps(store=store, blobs=wk.MemoryBlobStore(), tg=FakeTg(), uploader=FakeUploader(),
                   selector=ProxySelector(str(tmp_path / "none.json")), channel_id="-100777",
                   download_dir=str(tmp_path / "dl"), ffmpeg="ffmpeg", ffprobe="ffprobe")
    return deps


def html_post(pid="42"):
    return weibo.parse_mblog({"id": int(pid), "bid": "b" + pid, "text": SCREENSHOT_HTML}, "7453780346")


def test_text_job_sends_html_with_parse_mode(world):
    w = wk.Worker(world, "w")
    world.store.save_post(html_post())
    world.store.enqueue("7453780346", "42", "text", {})
    run(w.run_once())
    assert world.tg.parse_modes == ["HTML"]
    sent = world.tg.texts[0]
    assert '<a href="https://video.weibo.com/show?fid=1034:5380364613648431">官微的微博视频</a>' in sent
    assert "<span" not in sent and "class=" not in sent


def test_text_job_plain_post_stays_plain(world):
    w = wk.Worker(world, "w")
    post = weibo.Post(post_id="43", bid="b43", uid="7453780346", created_at="", text_raw="plain  exact 🎬")
    world.store.save_post(post)
    world.store.enqueue("7453780346", "43", "text", {})
    run(w.run_once())
    assert world.tg.parse_modes == [None]
    assert world.tg.texts == ["plain  exact 🎬"]


def _run_video(world, monkeypatch, tmp_path, post_obj):
    _fake_video_world(world, "ffmpeg", tmp_path, monkeypatch)
    w = wk.Worker(world, "w1")
    world.store.save_post(post_obj)
    world.store.enqueue("7453780346", post_obj.post_id, "resolve", {"post_url": post_obj.url})
    while run(w.run_once()):
        pass
    return world.uploader.sent[0]


@needs_ffmpeg
def test_video_caption_has_quality_and_original_html_text(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    sent = _run_video(world, monkeypatch, tmp_path, html_post("5379987788267776"))
    caption = sent["caption"]
    assert sent["parse_mode"] == "HTML"
    assert caption.startswith("[720p] ")
    assert '<a href="https://m.weibo.cn/search?containerid=x%26q%3D%23t%23">#话题#</a>' in caption
    assert caption.endswith("https://weibo.com/7453780346/b5379987788267776")
    assert weibo.utf16_len(caption) <= 1024


@needs_ffmpeg
def test_video_caption_plain_post(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    post = weibo.Post(post_id="88", bid="b88", uid="7453780346", created_at="",
                      text_raw="原文本 exactly 🎬", has_video=True)
    sent = _run_video(world, monkeypatch, tmp_path, post)
    assert sent["parse_mode"] is None
    assert sent["caption"] == "[720p] 原文本 exactly 🎬\nhttps://weibo.com/7453780346/b88"


@needs_ffmpeg
def test_video_caption_truncated_to_telegram_limit(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    post = weibo.parse_mblog({"id": 99, "bid": "b99", "text": SCREENSHOT_HTML * 60}, "7453780346")
    sent = _run_video(world, monkeypatch, tmp_path, post)
    assert weibo.utf16_len(sent["caption"]) <= 1024
    assert sent["caption"].count("<a ") == sent["caption"].count("</a>")
    assert sent["caption"].endswith(post.url)


# --------------------------------------------------------------- Telegram API fields

async def _server(handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    return server


def test_send_text_and_video_carry_parse_mode(tmp_path):
    seen = {}

    async def handler(request):
        if request.path.endswith("/sendMessage"):
            seen["message"] = await request.json()
            return web.json_response({"ok": True, "result": {"message_id": 11}})
        if request.path.endswith("/sendVideo"):
            reader = await request.multipart()
            fields = {}
            async for part in reader:
                if not part.filename:
                    fields[part.name] = await part.text()
            seen["video"] = fields
            return web.json_response({"ok": True, "result": {"message_id": 12, "video": {"file_id": "F1"}}})
        return web.json_response({"ok": False}, status=404)

    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 2048)

    async def go():
        server = await _server(handler)
        try:
            base = str(server.make_url("")).rstrip("/")
            async with TelegramClient(TOKEN, api_base=base) as tg:
                await tg.send_text("-100", '<a href="https://x">t</a>', parse_mode="HTML")
                await tg.send_video("-100", str(video), duration=3, width=1280, height=720,
                                    caption="[720p] t", parse_mode="HTML")
        finally:
            await server.close()

    run(go())
    assert seen["message"]["parse_mode"] == "HTML"
    assert seen["video"]["parse_mode"] == "HTML"


# ------------------------------------------------------------------------ /status

OWNER = 1001


def msg(text, user=OWNER):
    return {"text": text, "from": {"id": user}, "chat": {"id": user}}


@pytest.fixture
def bot_env():
    store = Store(mongomock.MongoClient()["bot"])
    store.ensure_indexes()
    router = CommandRouter(Context(store=store, tg=None, supervisor=None, owner_user_id=OWNER))
    return router, store


def _seed_status_jobs(store):
    post = html_post("5380375116776595")
    store.save_post(post)
    store.enqueue("7453780346", "5380375116776595", "video:720p25-avc1",
                  {"label": "720p25 avc1 (mp4_720p)", "height": 720, "post_url": post.url})
    store.enqueue("7453780346", "5380375116776595", "video:480p25-avc1",
                  {"label": "480p25 avc1 (mp4_hd)", "height": 480, "post_url": post.url})
    store.enqueue("7453780346", "5380375116776595", "images", {})
    store.update_job("7453780346:5380375116776595:video:720p25-avc1", None, status=st.DONE,
                     tg_message_id=4242, size_bytes=42_000_000, duration=168, attempts=1)
    store.update_job("7453780346:5380375116776595:video:480p25-avc1", None, status=st.BLOCKED,
                     attempts=3, error="file is 999 bytes; Bot API limit is 52428800 bytes")
    store.update_job("7453780346:5380375116776595:images", None, status=st.BLOCKED,
                     attempts=1, error="Weibo timeline API returned ok=-100: visitor required")


@pytest.mark.asyncio
async def test_status_overview_is_readable(bot_env):
    router, store = bot_env
    _seed_status_jobs(store)
    out = await router.handle_message(msg("/status"))
    assert "📊" in out and "✅ 1 done" in out and "🚫 2 blocked" in out
    assert "🎬 Video [480p]" in out  # blocked (active) job is listed
    assert "🖼 Images" in out
    # Completed jobs are NOT listed anymore (only in the counts header + detail views).
    assert "msg #4242" not in out and "[720p]" not in out and "100%" not in out
    assert "too large (>50MB)" in out
    assert "Weibo login/IP wall" in out
    assert "#话题#" in out  # post preview, HTML stripped
    assert "attempts=" not in out  # no raw job-dump lines anymore
    assert "5380375116776595:video" not in out


@pytest.mark.asyncio
async def test_status_detail_keeps_full_id_and_status(bot_env):
    router, store = bot_env
    _seed_status_jobs(store)
    detail = await router.handle_message(msg("/status 7453780346:5380375116776595:video:480p25-avc1"))
    assert "7453780346:5380375116776595:video:480p25-avc1" in detail
    assert "status: blocked" in detail
    assert "🎬 Video [480p]" in detail
    assert "too large (>50MB)" in detail
    by_post = await router.handle_message(msg("/status 5380375116776595"))
    assert "status: done" in by_post and "status: blocked" in by_post
    assert "40.1 MB" in by_post and "2:48" in by_post and "Telegram message: #4242" in by_post


# --------------------------------------------------------------------- post dates

CREATED = "Sat Dec 26 12:31:00 +0800 2026"


@pytest.mark.parametrize("raw,expected", [
    ("Sat Dec 26 12:31:00 +0800 2026", "26 Dec 2026"),
    ("Fri Jan 2 01:05:06 +0800 2026", "2 Jan 2026"),
    ("2026-12-26 12:31:00", "26 Dec 2026"),
    ("2026年12月26日 12:31", "26 Dec 2026"),
    ("", None),
    ("not a date", None),
])
def test_post_date_label_formats(raw, expected):
    assert weibo.post_date_label(raw) == expected


def test_text_job_appends_date_footer(world):
    w = wk.Worker(world, "w")
    post = weibo.Post(post_id="51", bid="b51", uid="7453780346", created_at=CREATED,
                      text_raw="hello 2026")
    world.store.save_post(post)
    world.store.enqueue("7453780346", "51", "text", {})
    run(w.run_once())
    assert world.tg.texts == ["hello 2026\n\n📅 26 Dec 2026"]
    job = world.store.get_job("7453780346:51:text")
    assert job["status"] == st.DONE and job["total_chunks"] == 1


def test_images_job_first_photo_caption_has_date(world, monkeypatch, tmp_path):
    w = wk.Worker(world, "w")
    post = weibo.Post(post_id="52", bid="b52", uid="7453780346", created_at=CREATED, text_raw="pics",
                      image_urls=["https://wx1.sinaimg.cn/a.jpg", "https://wx1.sinaimg.cn/b.jpg"])
    world.store.save_post(post)
    world.store.enqueue("7453780346", "52", "images",
                        {"image_urls": post.image_urls, "sent_images": 0})

    async def fake_download(self, url, job):
        path = tmp_path / "img.jpg"
        path.write_bytes(b"\xff\xd8\xff")
        return str(path)

    monkeypatch.setattr(wk.Worker, "_download_image", fake_download)
    run(w.run_once())
    assert world.tg.photo_captions[0] == "📅 26 Dec 2026"
    assert world.tg.photo_captions[1] is None


@needs_ffmpeg
def test_video_caption_includes_date(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    post = weibo.Post(post_id="53", bid="b53", uid="7453780346", created_at=CREATED,
                      text_raw="原文本 exactly", has_video=True)
    sent = _run_video(world, monkeypatch, tmp_path, post)
    assert sent["caption"] == "[720p] 原文本 exactly\n📅 26 Dec 2026\nhttps://weibo.com/7453780346/b53"
    assert weibo.utf16_len(sent["caption"]) <= 1024


# ------------------------------------------------------------- buttons / callbacks

class FakeCallbackTg:
    def __init__(self):
        self.edits = []
        self.answers = []

    async def edit_message_text(self, chat_id, message_id, text, parse_mode=None, reply_markup=None):
        self.edits.append((chat_id, message_id, text, reply_markup))
        return {"ok": True}

    async def answer_callback_query(self, qid, text=None, show_alert=False):
        self.answers.append((qid, text))
        return {"ok": True}


class FakeSupervisor:
    def __init__(self):
        self.redo_calls = []

    def start_redo(self, feed, force=False, scope="missing"):
        self.redo_calls.append((feed["feed_id"], scope))


def _cb_router(store, tg, sup):
    return CommandRouter(Context(store=store, tg=tg, supervisor=sup, owner_user_id=OWNER))


def _query(data, user=OWNER, mid=55, chat=999, qid="q1"):
    return {"id": qid, "data": data, "from": {"id": user},
            "message": {"chat": {"id": chat}, "message_id": mid}}


@pytest.mark.asyncio
async def test_status_reply_has_refresh_button_and_poc_layout(bot_env):
    router, store = bot_env
    _seed_status_jobs(store)
    out = await router.handle_message(msg("/status"))
    markup = getattr(out, "markup", None)
    assert markup and markup["inline_keyboard"][0][0]["callback_data"] == "status:refresh"
    assert "1. #话题#" in out  # numbered leech-style task with post preview
    assert "[○○○○○○○○○○] Blocked" in out  # progress bar for an active job (no done jobs shown)
    assert "BOT STATS" in out and "UP:" in out
    assert "Past:" in out


@pytest.mark.asyncio
async def test_status_refresh_button_edits_same_message(bot_env):
    _router, store = bot_env
    _seed_status_jobs(store)
    tg = FakeCallbackTg()
    router = _cb_router(store, tg, FakeSupervisor())
    await router.handle_callback_query(_query("status:refresh"))
    assert len(tg.edits) == 1
    chat_id, message_id, text, markup = tg.edits[0]
    assert (chat_id, message_id) == (999, 55)
    assert "📊 Tasks" in text and markup["inline_keyboard"][0][0]["text"] == "🔄 Refresh"
    assert tg.answers == [("q1", "Updated ✅")]


@pytest.mark.asyncio
async def test_redo_button_starts_chosen_scope(bot_env):
    _router, store = bot_env
    store.add_feed("7453780346", 1)
    tg = FakeCallbackTg()
    sup = FakeSupervisor()
    router = _cb_router(store, tg, sup)
    await router.handle_callback_query(_query("redo:1:videos"))
    assert sup.redo_calls == [(1, "videos")]
    assert "videos only" in tg.edits[0][2]
    assert tg.answers == [("q1", "Redo started 🔁")]


@pytest.mark.asyncio
async def test_callback_from_non_owner_is_denied(bot_env):
    _router, store = bot_env
    store.add_feed("7453780346", 1)
    tg = FakeCallbackTg()
    sup = FakeSupervisor()
    router = _cb_router(store, tg, sup)
    await router.handle_callback_query(_query("redo:1:all", user=999))
    assert sup.redo_calls == [] and tg.edits == []
    assert tg.answers == [("q1", "Not authorized")]


def test_edit_and_answer_callback_api_fields():
    seen = {}

    async def handler(request):
        seen[request.path.rsplit("/", 1)[-1]] = await request.json()
        return web.json_response({"ok": True, "result": True})

    async def go():
        server = await _server(handler)
        try:
            base = str(server.make_url("")).rstrip("/")
            async with TelegramClient(TOKEN, api_base=base) as tg:
                await tg.edit_message_text(999, 55, "new text",
                                           reply_markup={"inline_keyboard": []})
                await tg.answer_callback_query("q1", "Updated ✅")
        finally:
            await server.close()

    run(go())
    assert seen["editMessageText"]["message_id"] == 55
    assert seen["editMessageText"]["chat_id"] == 999
    assert "reply_markup" in seen["editMessageText"]
    assert seen["answerCallbackQuery"] == {"callback_query_id": "q1", "text": "Updated ✅"}


# --------------------------------------------------------------- MTProto diagnostics

def test_short_error_mtproto_hints():
    from bot import _short_error
    hint = _short_error("file exceeds 50 MB and LARGE_FILE_BACKEND is not mtproto")
    assert "MTProto OFF" in hint and "/about" in hint
    assert "MTProto upload failed" in _short_error("MTProto upload failed: AUTH_KEY_DUPLICATED")
    assert "too large" in _short_error("file is 999 bytes; Bot API limit is 52428800 bytes")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend,needle", [
    ("none", "MTProto OFF"),
    ("mtproto", "MTProto ON"),
])
async def test_about_shows_mtproto_state(bot_env, backend, needle):
    _router, store = bot_env
    router = CommandRouter(Context(store=store, tg=None, supervisor=None, owner_user_id=OWNER,
                                   large_file_backend=backend))
    out = await router.handle_message(msg("/about"))
    assert needle in out
    if backend == "none":
        assert "TELEGRAM_API_ID/HASH" in out


@pytest.mark.asyncio
async def test_about_detects_partial_mtproto_setup(bot_env):
    # Credentials present but LARGE_FILE_BACKEND missing: /about must say exactly that.
    _router, store = bot_env
    router = CommandRouter(Context(store=store, tg=None, supervisor=None, owner_user_id=OWNER,
                                   large_file_backend="none", mtproto_ready=True))
    out = await router.handle_message(msg("/about"))
    assert "MTProto OFF" in out and "Just add" in out and "LARGE_FILE_BACKEND=mtproto" in out


def test_parse_post_datetime_values():
    dt = weibo.parse_post_datetime("Sat Dec 26 12:31:00 +0800 2026")
    assert dt is not None and (dt.year, dt.month, dt.day, dt.hour) == (2026, 12, 26, 12)
    assert dt.utcoffset().total_seconds() == 8 * 3600
    assert weibo.parse_post_datetime("2026-12-26") is not None
    assert weibo.parse_post_datetime("2026年12月26日 12:31") is not None
    assert weibo.parse_post_datetime("garbage") is None
    assert weibo.parse_post_datetime("") is None
    # Ordering across the +0800 offset: 12:31 +0800 == 04:31 UTC < 05:00 UTC.
    assert dt < weibo.parse_post_datetime("2026-12-26 05:00:00")


# --------------------------------------------------------------- translation (/tra)

@pytest.mark.asyncio
async def test_status_all_done_shows_no_active_tasks(bot_env):
    router, store = bot_env
    _seed_status_jobs(store)
    store.update_job("7453780346:5380375116776595:video:480p25-avc1", None, status=st.DONE)
    store.update_job("7453780346:5380375116776595:images", None, status=st.DONE)
    out = await router.handle_message(msg("/status"))
    assert "No active tasks" in out and "✅ 3 done" in out
    assert "🎬 Video" not in out


@pytest.mark.asyncio
async def test_tra_prompt_has_language_buttons(bot_env):
    router, store = bot_env
    out = await router.handle_message(msg("/tra"))
    assert "Off (original" in out
    markup = getattr(out, "markup", None)
    assert markup
    datas = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert "tra:en" in datas and "tra:hi" in datas and "tra:off" in datas


@pytest.mark.asyncio
async def test_tra_textual_set_and_off(bot_env):
    router, store = bot_env
    out = await router.handle_message(msg("/tra en"))
    assert "English" in out and store.get_setting("translate_to") == "en"
    out = await router.handle_message(msg("/tra Hindi"))
    assert store.get_setting("translate_to") == "hi"
    out = await router.handle_message(msg("/tra off"))
    assert "OFF" in out and store.get_setting("translate_to") == ""


@pytest.mark.asyncio
async def test_tra_button_sets_language_and_persists(bot_env):
    _router, store = bot_env
    tg = FakeCallbackTg()
    sup = FakeSupervisor()
    router = _cb_router(store, tg, sup)
    await router.handle_callback_query(_query("tra:hi"))
    assert store.get_setting("translate_to") == "hi"
    assert "Hindi" in tg.edits[0][2]
    assert tg.answers == [("q1", "🌐 Hindi")]


def test_text_job_uses_saved_translation_language(world, monkeypatch):
    import translator as translator_mod

    world.store.set_setting("translate_to", "en")

    async def fake_translate(text, target, **kw):
        assert target == "en"
        return "TRANSLATED: " + text

    monkeypatch.setattr(translator_mod, "translate_text", fake_translate)
    w = wk.Worker(world, "w")
    post = weibo.Post(post_id="61", bid="b61", uid="7453780346", created_at=CREATED,
                      text_raw="你好世界")
    world.store.save_post(post)
    world.store.enqueue("7453780346", "61", "text", {})
    run(w.run_once())
    assert world.tg.texts == ["TRANSLATED: 你好世界\n\n📅 26 Dec 2026"]


def test_text_job_translation_failure_sends_original(world, monkeypatch):
    import translator as translator_mod

    world.store.set_setting("translate_to", "en")

    async def boom(text, target, **kw):
        raise RuntimeError("endpoint down")

    monkeypatch.setattr(translator_mod, "translate_text", boom)
    w = wk.Worker(world, "w")
    post = weibo.Post(post_id="62", bid="b62", uid="7453780346", created_at=CREATED,
                      text_raw="你好世界")
    world.store.save_post(post)
    world.store.enqueue("7453780346", "62", "text", {})
    run(w.run_once())
    assert world.tg.texts == ["你好世界\n\n📅 26 Dec 2026"]  # original, post not lost


def test_html_post_translation_preserves_links(world, monkeypatch):
    import translator as translator_mod

    world.store.set_setting("translate_to", "en")

    async def fake_html(html_text, target, **kw):
        return html_text.replace("全新片尾曲已经上线啦", "The new ending song is out")

    monkeypatch.setattr(translator_mod, "translate_html", fake_html)
    w = wk.Worker(world, "w")
    world.store.save_post(html_post("63"))
    world.store.enqueue("7453780346", "63", "text", {})
    run(w.run_once())
    assert world.tg.parse_modes == ["HTML"]
    assert "The new ending song is out" in world.tg.texts[0]
    assert '<a href="https://video.weibo.com/show?fid=1034:5380364613648431">官微的微博视频</a>' in world.tg.texts[0]


@needs_ffmpeg
def test_video_caption_body_translated(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    import translator as translator_mod

    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    world.store.set_setting("translate_to", "en")

    async def fake_translate(text, target, **kw):
        return "TRANSLATED BODY"

    monkeypatch.setattr(translator_mod, "translate_text", fake_translate)
    post = weibo.Post(post_id="64", bid="b64", uid="7453780346", created_at=CREATED,
                      text_raw="原文本 exactly", has_video=True)
    sent = _run_video(world, monkeypatch, tmp_path, post)
    # Body translated; quality tag, date and source link untouched.
    assert sent["caption"] == "[720p] TRANSLATED BODY\n📅 26 Dec 2026\nhttps://weibo.com/7453780346/b64"


# ------------------------------------------------------------- source attribution

def test_parse_mblog_extracts_screen_name():
    post = weibo.parse_mblog({"id": 5, "text": "x", "user": {"screen_name": "完美世界动画"}}, "7453780346")
    assert post.screen_name == "完美世界动画"
    assert weibo.parse_mblog({"id": 6, "text": "x"}, "7453780346").screen_name == ""


def _named_post(pid, text="完美世界动画正片", **kw):
    post = weibo.Post(post_id=pid, bid="b" + pid, uid="7453780346", created_at=CREATED,
                      text_raw=text, screen_name="完美世界动画", **kw)
    return post


def test_text_job_includes_source_and_date(world):
    w = wk.Worker(world, "w")
    world.store.save_post(_named_post("71"))
    world.store.enqueue("7453780346", "71", "text", {})
    run(w.run_once())
    assert world.tg.texts == ["完美世界动画正片\n\n📡 完美世界动画\n📅 26 Dec 2026"]


def test_text_job_source_translated_with_tra(world, monkeypatch):
    import translator as translator_mod

    world.store.set_setting("translate_to", "en")

    async def fake_translate(text, target, **kw):
        return {"完美世界动画正片": "PW main episode", "完美世界动画": "Perfect World Animation"}.get(text, text)

    monkeypatch.setattr(translator_mod, "translate_text", fake_translate)
    w = wk.Worker(world, "w")
    world.store.save_post(_named_post("72"))
    world.store.enqueue("7453780346", "72", "text", {})
    run(w.run_once())
    assert world.tg.texts == ["PW main episode\n\n📡 Perfect World Animation\n📅 26 Dec 2026"]


def test_images_caption_includes_source_and_date(world, monkeypatch, tmp_path):
    w = wk.Worker(world, "w")
    post = _named_post("73", text="pics", image_urls=["https://wx1.sinaimg.cn/a.jpg"])
    world.store.save_post(post)
    world.store.enqueue("7453780346", "73", "images",
                        {"image_urls": post.image_urls, "sent_images": 0})

    async def fake_download(self, url, job):
        path = tmp_path / "img.jpg"
        path.write_bytes(b"\xff\xd8\xff")
        return str(path)

    monkeypatch.setattr(wk.Worker, "_download_image", fake_download)
    run(w.run_once())
    assert world.tg.photo_captions[0] == "📡 完美世界动画\n📅 26 Dec 2026"


@needs_ffmpeg
def test_video_caption_includes_source_line(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    post = _named_post("74", text="原文本 exactly", has_video=True)
    sent = _run_video(world, monkeypatch, tmp_path, post)
    assert sent["caption"] == ("[720p] 原文本 exactly\n📡 完美世界动画\n"
                                "📅 26 Dec 2026\nhttps://weibo.com/7453780346/b74")


@pytest.mark.asyncio
async def test_rss_shows_translated_source_name(bot_env, monkeypatch):
    router, store = bot_env
    store.add_feed("7453780346", 1)
    store.update_feed("7453780346", screen_name="完美世界动画")
    store.set_setting("translate_to", "en")

    async def fake_translate(text, target, **kw):
        assert target == "en"
        return "Perfect World Animation"

    monkeypatch.setattr("bot.translate_text", fake_translate)
    out = await router.handle_message(msg("/rss"))
    assert "#1" in out and "Perfect World Animation (7453780346)" in out


# --------------------------------------------------------------- /tra live probe + error surfacing

@pytest.mark.asyncio
async def test_tra_direct_set_reports_live_probe_success(bot_env, monkeypatch):
    router, store = bot_env

    async def fake_translate(text, target, **kw):
        return "Hello, world! This is a test."

    monkeypatch.setattr("bot.translate_text", fake_translate)
    out = await router.handle_message(msg("/tra en"))
    assert "English" in out and store.get_setting("translate_to") == "en"
    assert "✅ Live test works" in out and "Hello, world!" in out


@pytest.mark.asyncio
async def test_tra_direct_set_probe_failure_still_sets_language(bot_env, monkeypatch):
    router, store = bot_env

    async def fake_translate(text, target, **kw):
        raise RuntimeError("endpoint down")

    monkeypatch.setattr("bot.translate_text", fake_translate)
    out = await router.handle_message(msg("/tra en"))
    assert store.get_setting("translate_to") == "en"  # language still saved
    assert "Live test FAILED" in out


@pytest.mark.asyncio
async def test_about_shows_translation_language_and_last_error(bot_env):
    router, store = bot_env
    store.set_setting("translate_to", "en")
    store.set_setting("translate_last_error", "to en at 2026-12-26 09:00:00: RuntimeError: boom")
    out = await router.handle_message(msg("/about"))
    assert "Translation: English" in out and "last error" in out and "boom" in out


def test_worker_records_and_clears_translation_error(world, monkeypatch):
    import translator as translator_mod

    world.store.set_setting("translate_to", "en")

    async def boom(text, target, **kw):
        raise RuntimeError("all endpoints down")

    monkeypatch.setattr(translator_mod, "translate_text", boom)
    w = wk.Worker(world, "w")
    world.store.save_post(_named_post("81"))
    world.store.enqueue("7453780346", "81", "text", {})
    run(w.run_once())
    assert world.tg.texts[0].startswith("完美世界动画正片")  # original sent, not lost
    recorded = world.store.get_setting("translate_last_error")
    assert "to en" in recorded and "RuntimeError" in recorded

    async def ok(text, target, **kw):
        return {"完美世界动画正片": "PW main episode", "完美世界动画": "Perfect World Animation"}.get(text, text)

    monkeypatch.setattr(translator_mod, "translate_text", ok)
    world.store.save_post(_named_post("82"))
    world.store.enqueue("7453780346", "82", "text", {})
    run(w.run_once())
    assert world.store.get_setting("translate_last_error") == ""  # cleared on success


@pytest.mark.asyncio
async def test_tra_probe_falls_back_to_saved_proxy(monkeypatch, bot_env):
    """Direct IP rate-limited (429) -> the /tra live probe succeeds via a saved proxy."""
    _router, store = bot_env
    calls = []

    async def fake_translate(text, target, proxy=None, timeout=None, **kw):
        calls.append(proxy)
        if proxy is None:
            raise RuntimeError("429 rate limited")
        return "Hello, world! This is a test."

    monkeypatch.setattr("bot.translate_text", fake_translate)

    class Sel:
        def candidates(self):
            return [None, "socks5://10.0.0.9:1080"]

    class Sup:
        selector = Sel()

        async def restart_workers(self):
            pass

        def start_redo(self, *a, **kw):
            pass

    router = CommandRouter(Context(store=store, tg=None, supervisor=Sup(), owner_user_id=OWNER))
    out = await router.handle_message(msg("/tra en"))
    assert calls == [None, "socks5://10.0.0.9:1080"]
    assert "via proxy" in out and "10.0.0.9" in out and "Hello, world!" in out
    assert store.get_setting("translate_to") == "en"


# --------------------------------------------------------------- /rss pagination

def _seed_many_feeds(store, n=12):
    from datetime import datetime
    for i in range(1, n + 1):
        store.add_feed(str(1000 + i), 1)
        store.update_feed(str(1000 + i), screen_name=f"Channel {i}",
                          last_post_id=str(5000 + i),
                          last_checked_at=datetime(2026, 12, 26, 9, 12, 24, 918000))
    store.update_feed("1002", last_error="Weibo timeline API returned ok=0: visitor required")


def _rss_datas(out):
    markup = getattr(out, "markup", None)
    assert markup
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


@pytest.mark.asyncio
async def test_rss_first_page_is_tidy_and_paged(bot_env):
    router, store = bot_env
    _seed_many_feeds(store)
    out = await router.handle_message(msg("/rss"))
    text = str(out)
    assert "RSS feeds (12)" in text and "Page 1 of 3" in text and "showing 1-5" in text
    assert "#1" in text and "#5" in text and "#6" not in text  # page 1 only, no overflow
    assert "checked: 26 Dec 2026, 09:12" in text and "918000" not in text  # no raw microseconds
    assert "error: Weibo timeline API returned ok=0" in text
    datas = _rss_datas(out)
    assert "rss:2" in datas and "rss:0" not in datas and "rss:1" in datas  # Next + counter, no Prev


@pytest.mark.asyncio
async def test_rss_page_arg_and_next_button_callback(bot_env):
    _router, store = bot_env
    _seed_many_feeds(store)
    router = _router
    out3 = await router.handle_message(msg("/rss 3"))
    assert "#11" in str(out3) and "#12" in str(out3) and "Page 3 of 3" in str(out3)
    datas3 = _rss_datas(out3)
    assert "rss:2" in datas3 and "rss:4" not in datas3  # Prev present, no Next past the end

    clamped = await router.handle_message(msg("/rss 99"))
    assert "Page 3 of 3" in str(clamped)  # out-of-range page clamps to the last page

    tg = FakeCallbackTg()
    cb = _cb_router(store, tg, FakeSupervisor())
    await cb.handle_callback_query(_query("rss:2"))
    text = tg.edits[0][2]
    assert "Page 2 of 3" in text and "#6" in text and "#10" in text and "#11" not in text
    datas = [b["callback_data"] for row in tg.edits[0][3]["inline_keyboard"] for b in row]
    assert datas == ["rss:1", "rss:2", "rss:3"]  # Prev, counter, Next


@pytest.mark.asyncio
async def test_rss_single_page_has_no_buttons(bot_env):
    router, store = bot_env
    store.add_feed("7453780346", 1)
    store.update_feed("7453780346", screen_name="Perfect World Animation")
    out = await router.handle_message(msg("/rss"))
    assert "Page 1 of 1" in str(out)
    assert not getattr(out, "markup", None)  # plain text, no pointless buttons
