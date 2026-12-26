import asyncio
import os
import shutil

import mongomock
import pytest

import store as st
import weibo
import worker as wk
from proxy_pool import ProxySelector
from store import Store
from conftest import needs_ffmpeg
from telegram_api import FileTooLargeForBotApi
from test_media import make_video  # noqa: F401  (helper reuse)


class FakeTg:
    def __init__(self):
        self.texts = []
        self.parse_modes = []
        self.photos = []
        self.photo_captions = []
        self.docs = []
        self._mid = 100

    def _next(self):
        self._mid += 1
        return self._mid

    async def send_texts(self, chat, chunks, parse_mode=None):
        self.parse_modes.append(parse_mode)
        ids = []
        for c in chunks:
            self.texts.append(c)
            ids.append(self._next())
        return ids

    async def send_photo(self, chat, path, caption=None):
        self.photos.append(path)
        self.photo_captions.append(caption)
        return {"message_id": self._next()}

    async def send_document(self, chat, path, caption=None):
        self.docs.append(path)
        return {"message_id": self._next()}


class FakeUploader:
    def __init__(self, limit=None):
        self.sent = []
        self.max_bytes = limit

    async def send_video(self, chat, path, *, duration, width, height, caption, thumb, parse_mode=None):
        size = os.path.getsize(path)
        if self.max_bytes is not None and size > self.max_bytes:
            raise FileTooLargeForBotApi(f"file is {size} bytes", permanent=True)
        thumb_magic = open(thumb, "rb").read(3) if thumb else b""
        self.sent.append({"path": path, "duration": duration, "width": width, "height": height,
                          "caption": caption, "thumb": thumb, "parse_mode": parse_mode, "size": size, "thumb_magic": thumb_magic,
                          "thumb_size": os.path.getsize(thumb) if thumb else 0})
        return wk.UploadResult(message_id=len(self.sent) + 500, file_id=f"file{len(self.sent)}")


@pytest.fixture
def world(tmp_path):
    store = Store(mongomock.MongoClient()["pipe"])
    store.ensure_indexes()
    tg = FakeTg()
    uploader = FakeUploader()
    blobs = wk.MemoryBlobStore()
    deps = wk.Deps(store=store, blobs=blobs, tg=tg, uploader=uploader, selector=ProxySelector(str(tmp_path / "none.json")),
                   channel_id="-100777", download_dir=str(tmp_path / "dl"), ffmpeg="ffmpeg", ffprobe="ffprobe")
    return deps


def post(pid, text="raw 文本 \n\n  keep spacing  ", images=(), video=False, created_at="now"):
    return weibo.Post(post_id=pid, bid="b" + pid, uid="7453780346", created_at=created_at, text_raw=text,
                      image_urls=list(images), has_video=video)


def run(coro):
    return asyncio.run(coro)


def test_baseline_then_new_posts_detected_with_exact_text(world, monkeypatch):
    w = wk.Worker(world, "w1")
    world.store.add_feed("7453780346", 1)
    batches = [[post("3", "old")], [post("4", "  new text\n\nexact  "), post("3", "old")]]

    async def fake_list(uid, max_pages):
        return batches.pop(0)
    monkeypatch.setattr(w, "_http_list", fake_list)
    assert run(w.poll_once())["new_posts"] == 0          # baseline: history is recorded, not sent
    assert world.store.jobs.count_documents({}) == 0
    assert run(w.poll_once())["new_posts"] == 1
    job = world.store.get_job("7453780346:4:text")
    assert job is not None and job["status"] == st.QUEUED
    assert world.store.get_post("7453780346", "4")["text_raw"] == "  new text\n\nexact  "
    while run(w.run_once()):
        pass
    assert world.tg.texts == ["  new text\n\nexact  "]


def test_long_text_split_into_exact_messages(world):
    w = wk.Worker(world, "w1")
    text = ("段落。" * 1000) + "\n" + ("x" * 9000)
    world.store.save_post(post("9", text))
    world.store.enqueue("7453780346", "9", "text", {})
    assert run(w.run_once())
    assert len(world.tg.texts) >= 3
    assert "".join(world.tg.texts) == text
    assert world.store.get_job("7453780346:9:text")["status"] == st.DONE


def test_images_and_text_only_upload(world, monkeypatch, tmp_path):
    w = wk.Worker(world, "w1")
    urls = ["https://wx1.sinaimg.cn/large/a.jpg", "https://wx2.sinaimg.cn/large/b.png"]
    world.store.save_post(post("5", "photo caption-free", images=urls))
    world.store.enqueue("7453780346", "5", "text", {})
    world.store.enqueue("7453780346", "5", "images", {"image_urls": urls, "sent_images": 0, "post_url": "x"})
    world.store.save_post(post("6", "text only"))
    world.store.enqueue("7453780346", "6", "text", {})

    async def fake_download(self, url, job):
        p = tmp_path / ("img" + os.path.splitext(url)[1])
        p.write_bytes(b"\xff\xd8\xff" + b"0" * 100)
        return str(p)
    monkeypatch.setattr(wk.Worker, "_download_image", fake_download)
    while run(w.run_once()):
        pass
    assert len(world.tg.photos) == 2
    assert world.store.get_job("7453780346:5:images")["status"] == st.DONE
    assert world.store.get_job("7453780346:6:text")["status"] == st.DONE
    assert world.tg.texts == ["photo caption-free", "text only"]


def test_image_resume_does_not_resend_sent_images(world, monkeypatch, tmp_path):
    w = wk.Worker(world, "w1")
    urls = ["https://wx1.sinaimg.cn/a.jpg", "https://wx1.sinaimg.cn/b.jpg"]
    world.store.enqueue("7453780346", "5", "images", {"image_urls": urls, "sent_images": 1, "post_url": "x", "tg_message_ids": [1]})
    calls = []

    async def fake_download(self, url, job):
        calls.append(url)
        p = tmp_path / "x.jpg"
        p.write_bytes(b"\xff\xd8\xff")
        return str(p)
    monkeypatch.setattr(wk.Worker, "_download_image", fake_download)
    run(w.run_once())
    assert calls == [urls[1]]
    assert world.store.get_job("7453780346:5:images")["status"] == st.DONE


@needs_ffmpeg
def _fake_video_world(world, ffmpeg_bin, tmp_path, monkeypatch, formats_height=720):
    src = make_video(ffmpeg_bin, str(tmp_path / "source.mp4"), height=formats_height, width=formats_height * 16 // 9, seconds=3)
    downloads = []

    async def fake_extract(url, proxy=None, cookie=None):
        return {"formats": [
            {"format_id": f"mp4_{formats_height}p", "height": formats_height, "width": formats_height * 16 // 9,
             "fps": 30, "vcodec": "avc1.640028", "acodec": "mp4a.40.2", "ext": "mp4", "tbr": 1000},
            {"format_id": "subs", "ext": "vtt", "vcodec": "none", "acodec": "none"},
        ]}

    async def fake_download(url, rendition, download_dir, name, proxy=None, ffmpeg="ffmpeg", progress=None, cookie=None):
        downloads.append(rendition.format_id)
        dest = os.path.join(download_dir, name + ".mp4")
        shutil.copy(src, dest)
        return dest
    monkeypatch.setattr(weibo, "extract_formats", fake_extract)
    monkeypatch.setattr(weibo, "download_rendition", fake_download)
    return downloads


@needs_ffmpeg
def test_video_pipeline_verified_metadata_thumbnail_and_upload(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    world.uploader = FakeUploader()
    downloads = _fake_video_world(world, ffmpeg_bin, tmp_path, monkeypatch)
    w = wk.Worker(world, "w1")
    world.store.save_post(post("5379987788267776", "video text", video=True))
    world.store.enqueue("7453780346", "5379987788267776", "resolve", {"post_url": "https://weibo.com/7453780346/Pxyz"})
    while run(w.run_once()):
        pass
    jobs = world.store.jobs_by_post_id("5379987788267776")
    video = next(j for j in jobs if j["kind"].startswith("video:") and j["status"] == st.DONE)
    assert downloads == ["mp4_720p"]
    sent = world.uploader.sent[0]
    assert sent["width"] == 1280 and sent["height"] == 720 and sent["duration"] == 3
    assert "720p" in video["label"] and "mp4_720p" in video["label"]
    assert sent["thumb_magic"] == b"\xff\xd8\xff" and 0 < sent["thumb_size"] <= 200 * 1024
    assert video["sha256"] and video["size_bytes"] == sent["size"]
    assert video["faststart"] is True
    assert video["tg_message_id"] and video["tg_file_id"]
    # durable copy removed after confirmed upload; no leftover media in download dir
    assert world.blobs.blobs == {}
    assert not [f for f in os.listdir(world.download_dir) if f.endswith(".mp4")]


@needs_ffmpeg
def test_large_file_is_blocked_not_skipped_then_resumes_without_redownload(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    world.uploader = FakeUploader(limit=1000)  # simulate: file exceeds the bot-only limit
    downloads = _fake_video_world(world, ffmpeg_bin, tmp_path, monkeypatch)
    w = wk.Worker(world, "w1")
    world.store.save_post(post("77", "big", video=True))
    world.store.enqueue("7453780346", "77", "resolve", {"post_url": "https://weibo.com/7453780346/Pbig"})
    while run(w.run_once()):
        pass
    blocked = [j for j in world.store.jobs_by_post_id("77") if j["status"] == st.BLOCKED and j["kind"].startswith("video:")]
    assert len(blocked) == 1 and "exceeds" in blocked[0]["error"]
    assert blocked[0]["storage_key"] in world.blobs.blobs      # durable copy kept, nothing lost
    assert world.uploader.sent == []

    # Owner enables a larger path (simulated by raising the limit) and redoes: resume from storage.
    world.uploader.max_bytes = None  # owner enabled a large-file path
    world.store.requeue_for_redo("7453780346", force=False)
    while run(w.run_once()):
        pass
    assert downloads == ["mp4_720p"]          # no re-download
    assert len(world.uploader.sent) == 1      # exactly one upload
    done = world.store.get_job(blocked[0]["_id"])
    assert done["status"] == st.DONE


@needs_ffmpeg
def test_restart_mid_job_resumes_once_and_done_is_never_repeated(world, ffmpeg_bin, ffprobe_bin, monkeypatch, tmp_path):
    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    world.uploader = FakeUploader()
    downloads = _fake_video_world(world, ffmpeg_bin, tmp_path, monkeypatch)
    old = wk.Worker(world, "old")
    world.store.save_post(post("88", "t", video=True))
    world.store.enqueue("7453780346", "88", "resolve", {"post_url": "https://weibo.com/7453780346/Pz"})
    run(old.run_once())  # resolve creates rendition jobs
    # Simulate: old worker claimed the video job and then the process restarted before upload.
    job = world.store.claim_job("old")
    assert job["kind"].startswith("video:")
    assert world.store.release_owner("old") == 1
    new = wk.Worker(world, "new")
    while run(new.run_once()):
        pass
    while run(new.run_once()):
        pass
    assert len(world.uploader.sent) == 1
    assert downloads == ["mp4_720p"]
    assert world.store.get_job(job["_id"])["status"] == st.DONE
    # A second restart must not upload again.
    again = wk.Worker(world, "again")
    assert run(again.run_once()) is False
    assert len(world.uploader.sent) == 1


def test_permanent_telegram_error_blocks_instead_of_retrying_forever(world):
    from telegram_api import TelegramError

    class BadTg(FakeTg):
        async def send_texts(self, chat, chunks, parse_mode=None):
            raise TelegramError("sendMessage failed (400): chat not found", code=400, permanent=True)

    world.tg = BadTg()
    w = wk.Worker(world, "w")
    world.store.save_post(post("1", "hi"))
    world.store.enqueue("7453780346", "1", "text", {})
    run(w.run_once())
    job = world.store.get_job("7453780346:1:text")
    assert job["status"] == st.BLOCKED and "chat not found" in job["error"]


def test_transient_failure_retries_with_backoff(world):
    class FlakyTg(FakeTg):
        async def send_texts(self, chat, chunks, parse_mode=None):
            raise RuntimeError("temporary network glitch")

    world.tg = FlakyTg()
    w = wk.Worker(world, "w")
    world.store.save_post(post("1", "hi"))
    world.store.enqueue("7453780346", "1", "text", {})
    run(w.run_once())
    job = world.store.get_job("7453780346:1:text")
    assert job["status"] == st.FAILED and job["next_attempt_at"] > st.utcnow()


def test_redo_videos_scope_only_touches_video_jobs(world, monkeypatch):
    w = wk.Worker(world, "w1")
    world.store.add_feed("7453780346", 1)
    vpost = post("10", "video post", video=True)
    tpost = post("11", "text post")
    world.store.save_post(vpost)
    world.store.save_post(tpost)
    for kind in ("text", "resolve", "video:720p25-avc1"):
        world.store.enqueue("7453780346", "10", kind, {})
        world.store.update_job(f"7453780346:10:{kind}", None, status=st.DONE)
    world.store.enqueue("7453780346", "11", "text", {})
    world.store.update_job("7453780346:11:text", None, status=st.DONE)

    async def fake_list(uid, max_pages):
        return [vpost, tpost]

    monkeypatch.setattr(w, "_http_list", fake_list)
    result = run(w.redo_feed(world.store.get_feed(1), scope="videos"))
    assert result["scope"] == "videos" and result["queued"] >= 2
    # Video work is queued again; text work stays done (untouched).
    assert world.store.get_job("7453780346:10:video:720p25-avc1")["status"] == st.QUEUED
    assert world.store.get_job("7453780346:10:resolve")["status"] == st.QUEUED
    assert world.store.get_job("7453780346:10:text")["status"] == st.DONE
    assert world.store.get_job("7453780346:11:text")["status"] == st.DONE


@pytest.mark.parametrize("wh,expected", [
    ((4000, 3000), None),          # already fits
    ((1080, 1920), None),          # normal portrait fits
    ((0, 100), None),              # degenerate: leave alone
    ((8000, 4000), (6600, 3300)), # sum over limit -> scaled to 9900 total
    ((20000, 500), (9420, 471)),   # ratio + sum violations
    ((500, 20000), (471, 9420)),
])
def test_photo_target_dims(wh, expected):
    result = wk._photo_target_dims(*wh)
    assert result == expected
    if result is not None:
        assert result[0] + result[1] <= 10000
        assert max(result) <= 20 * min(result)


@needs_ffmpeg
def test_fit_photo_downscales_oversized_image(world, ffmpeg_bin, ffprobe_bin, tmp_path):
    import subprocess

    world.ffmpeg, world.ffprobe = ffmpeg_bin, ffprobe_bin
    big = tmp_path / "big.jpg"
    subprocess.run([ffmpeg_bin, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=12000x4000",
                    "-frames:v", "1", str(big)], check=True)
    small = tmp_path / "small.jpg"
    subprocess.run([ffmpeg_bin, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=800x600",
                    "-frames:v", "1", str(small)], check=True)
    w = wk.Worker(world, "w1")
    fitted = run(w._fit_photo(str(big)))
    assert fitted != str(big)
    data = run(__import__("media").probe(fitted, ffprobe_bin))
    stream = next(s for s in data["streams"] if s.get("codec_type") == "video")
    width, height = int(stream["width"]), int(stream["height"])
    assert width + height <= 10000 and max(width, height) <= 20 * min(width, height)
    # Already-fitting images pass through untouched.
    assert run(w._fit_photo(str(small))) == str(small)


def _dated(pid, created_at, text="x"):
    return post(pid, text=text, created_at=created_at)


def _poll_batches(w, monkeypatch, batches):
    async def fake_list(uid, max_pages):
        return batches.pop(0)

    monkeypatch.setattr(w, "_http_list", fake_list)


def test_poll_pinned_post_first_does_not_break_latest_detection(world, monkeypatch):
    # Baseline listing has the pinned (ancient) post first; the watermark must be
    # the newest BY DATE (a=200), not the first-listed pinned post.
    w = wk.Worker(world, "w1")
    world.store.add_feed("7453780346", 1)
    pinned = _dated("100", "Thu Jan 1 10:00:00 +0800 2026")
    a = _dated("200", "Sun Dec 20 10:00:00 +0800 2026")
    b = _dated("190", "Sat Dec 19 10:00:00 +0800 2026")
    c = _dated("300", "Sat Dec 26 10:00:00 +0800 2026")
    _poll_batches(w, monkeypatch, [[pinned, a, b], [pinned, c, a, b]])
    assert run(w.poll_once())["new_posts"] == 0  # baseline: recorded, not sent
    assert world.store.jobs.count_documents({}) == 0
    feed = world.store.get_feed(1)
    assert feed["last_post_id"] == "200" and "2026-12-20" in feed["latest_post_at"]
    assert run(w.poll_once())["new_posts"] == 1  # only c is genuinely new
    assert world.store.get_job("7453780346:300:text") is not None
    assert world.store.jobs_for_post("7453780346", "100") == []  # pinned never uploaded


def test_poll_newly_pinned_old_post_is_skipped(world, monkeypatch):
    # The pinned post appears only AFTER baseline: unseen, but older than the
    # watermark, so polling must record it without uploading it.
    w = wk.Worker(world, "w1")
    world.store.add_feed("7453780346", 1)
    a = _dated("200", "Sun Dec 20 10:00:00 +0800 2026")
    b = _dated("190", "Sat Dec 19 10:00:00 +0800 2026")
    pinned = _dated("150", "Tue Dec 1 10:00:00 +0800 2026")
    c = _dated("300", "Sat Dec 26 10:00:00 +0800 2026")
    _poll_batches(w, monkeypatch, [[a, b], [pinned, a, b], [pinned, c, a, b]])
    assert run(w.poll_once())["new_posts"] == 0
    assert run(w.poll_once())["new_posts"] == 0  # pinned on top, but old -> skipped
    assert world.store.get_post("7453780346", "150") is not None  # recorded as seen
    assert world.store.jobs_for_post("7453780346", "150") == []
    assert run(w.poll_once())["new_posts"] == 1  # c (newest by date) still detected
    assert world.store.get_job("7453780346:300:text") is not None
    assert world.store.jobs_for_post("7453780346", "150") == []


def test_poll_same_second_new_post_detected_by_id(world, monkeypatch):
    # A genuinely new post with the same timestamp as the watermark post must
    # still be detected (id tie-break), not skipped as "not newer".
    w = wk.Worker(world, "w1")
    world.store.add_feed("7453780346", 1)
    ts = "Sat Dec 26 10:00:00 +0800 2026"
    a = _dated("100", ts)
    b = _dated("101", ts)
    _poll_batches(w, monkeypatch, [[a], [b, a]])
    assert run(w.poll_once())["new_posts"] == 0
    assert run(w.poll_once())["new_posts"] == 1
    assert world.store.get_job("7453780346:101:text") is not None


def test_poll_captures_feed_screen_name(world, monkeypatch):
    w = wk.Worker(world, "w1")
    world.store.add_feed("7453780346", 1)
    p1 = post("500", created_at="Sat Dec 26 10:00:00 +0800 2026")
    p1.screen_name = "完美世界动画"

    async def fake_list(uid, max_pages):
        return [p1]

    monkeypatch.setattr(w, "_http_list", fake_list)
    run(w.poll_once())
    assert world.store.get_feed(1)["screen_name"] == "完美世界动画"
    assert world.store.get_post("7453780346", "500")["screen_name"] == "完美世界动画"
