"""Pipeline: feed polling, job enqueueing and resumable processing of text, images and video renditions."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Protocol

import httpx

import media
import store as st
import translator
import weibo
from config import BOT_API_UPLOAD_LIMIT
from redact import redact
from telegram_api import FileTooLargeForBotApi, TelegramClient, TelegramError
from proxy_pool import ProxySelector

log = logging.getLogger("worker")
IMAGE_PHOTO_LIMIT = 10 * 1024 * 1024  # Bot API sendPhoto limit; larger images go as documents


def _photo_target_dims(width: int, height: int) -> tuple[int, int] | None:
    """Telegram sendPhoto rejects images with w+h > 10000 or aspect ratio > 20:1
    (PHOTO_INVALID_DIMENSIONS). Returns fitting target dims, or None if already fine."""
    if width <= 0 or height <= 0:
        return None
    if width + height <= 10000 and max(width, height) <= 20 * min(width, height):
        return None
    w, h = float(width), float(height)
    for _ in range(6):
        if w > 20 * h:
            w = 20 * h
        if h > 20 * w:
            h = 20 * w
        scale = 9900.0 / (w + h)
        if scale < 1:
            w *= scale
            h *= scale
        wi, hi = max(1, int(w)), max(1, int(h))
        if wi + hi <= 10000 and max(wi, hi) <= 20 * min(wi, hi):
            return wi, hi
        w, h = float(wi), float(hi)
    return max(1, int(w)), max(1, int(h))


class LargeFileBackendUnavailable(RuntimeError):
    """Raised when a file exceeds the Bot API limit and no approved large-file backend is configured."""


class BlobStore(Protocol):
    async def put(self, path: str, name: str) -> str: ...
    async def get(self, key: str, dest: str) -> str: ...
    async def delete(self, key: str) -> None: ...


class GridFSBlobStore:
    """Durable media storage in MongoDB GridFS (survives Koyeb's ephemeral disk)."""

    def __init__(self, db: Any):
        import gridfs
        self._fs = gridfs.GridFS(db)

    async def put(self, path: str, name: str) -> str:
        def _run() -> str:
            with open(path, "rb") as fh:
                return str(self._fs.put(fh, filename=name))
        return await asyncio.to_thread(_run)

    async def get(self, key: str, dest: str) -> str:
        from bson import ObjectId

        def _run() -> str:
            with self._fs.get(ObjectId(key)) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            return dest
        return await asyncio.to_thread(_run)

    async def delete(self, key: str) -> None:
        from bson import ObjectId

        def _run() -> None:
            try:
                self._fs.delete(ObjectId(key))
            except Exception:  # noqa: BLE001 - already gone is fine
                pass
        await asyncio.to_thread(_run)


class MemoryBlobStore:
    """In-memory blob store for tests."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self._n = 0

    async def put(self, path: str, name: str) -> str:
        self._n += 1
        key = f"blob{self._n}"
        with open(path, "rb") as fh:
            self.blobs[key] = fh.read()
        return key

    async def get(self, key: str, dest: str) -> str:
        with open(dest, "wb") as fh:
            fh.write(self.blobs[key])
        return dest

    async def delete(self, key: str) -> None:
        self.blobs.pop(key, None)


@dataclass
class UploadResult:
    message_id: int
    file_id: str | None


class Uploader(Protocol):
    max_bytes: int | None  # None = no size limit enforced by this path

    async def send_video(self, chat_id: str, path: str, *, duration: int, width: int, height: int,
                         caption: str, thumb: str | None, parse_mode: str | None = None) -> UploadResult: ...


class BotApiUploader:
    """Bot API path (<= 50 MB). Files above the limit are rejected explicitly, never truncated."""

    max_bytes = BOT_API_UPLOAD_LIMIT

    def __init__(self, tg: TelegramClient):
        self.tg = tg

    async def send_video(self, chat_id: str, path: str, *, duration: int, width: int, height: int,
                         caption: str, thumb: str | None, parse_mode: str | None = None) -> UploadResult:
        msg = await self.tg.send_video(chat_id, path, duration=duration, width=width, height=height,
                                       caption=caption, thumb_path=thumb, parse_mode=parse_mode)
        video = msg.get("video") or {}
        return UploadResult(int(msg["message_id"]), video.get("file_id"))


class RoutingUploader:
    """Files up to the Bot API limit go through the Bot API; larger files go through MTProto."""

    max_bytes = None

    def __init__(self, bot_api: "BotApiUploader", mtproto: Any, large_file_chat_id: str | None = None):
        self.bot_api = bot_api
        self.mtproto = mtproto
        # Destination for >50 MB MTProto uploads (owner DM by default in main.py);
        # None keeps the historical behaviour of posting them to the channel.
        self.large_file_chat_id = large_file_chat_id

    async def send_video(self, chat_id: str, path: str, *, duration: int, width: int, height: int,
                         caption: str, thumb: str | None, parse_mode: str | None = None) -> UploadResult:
        kwargs = dict(duration=duration, width=width, height=height, caption=caption, thumb=thumb)
        if os.path.getsize(path) <= BOT_API_UPLOAD_LIMIT:
            return await self.bot_api.send_video(chat_id, path, parse_mode=parse_mode, **kwargs)
        if self.mtproto is None:
            raise LargeFileBackendUnavailable("file exceeds 50 MB and LARGE_FILE_BACKEND is not mtproto")
        # MTProto path has no parse_mode plumbing: send the caption as plain readable text.
        if parse_mode == "HTML":
            kwargs["caption"] = weibo.html_to_plain_text(caption)
        return await self.mtproto.send_video(self.large_file_chat_id or chat_id, path, **kwargs)


@dataclass
class Deps:
    store: st.Store
    blobs: BlobStore
    tg: TelegramClient
    uploader: Uploader
    selector: ProxySelector
    channel_id: str
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    download_dir: str = "/tmp/weibo-bot"
    poll_interval: int = 300
    weibo_cookie: str = ""  # logged-in WEIBO_COOKIE (SUB=...); empty = guest-only (timelines fail ok=-100)


class Worker:
    def __init__(self, deps: Deps, worker_id: str):
        self.d = deps
        self.worker_id = worker_id
        self.draining = False
        self.busy = False
        os.makedirs(deps.download_dir, exist_ok=True)

    # ------------------------------------------------------------- proxy fallback
    async def with_fallback(self, op: Callable[[str | None], Awaitable[Any]], label: str) -> Any:
        """Direct connection first; saved proxies only if direct access fails."""
        last: Exception | None = None
        secrets = tuple(s for s in (self.d.weibo_cookie,) if s)
        for proxy in self.d.selector.candidates():
            try:
                return await op(proxy)
            except Exception as exc:  # noqa: BLE001
                last = exc
                log.warning("%s failed via %s: %s", label, "direct" if proxy is None else "proxy",
                            redact(exc, (proxy or "", *secrets)))
        raise RuntimeError(f"{label} failed on all routes: {redact(last, secrets)}")

    async def _http_list(self, uid: str, max_pages: int) -> list[weibo.Post]:
        async def op(proxy: str | None) -> list[weibo.Post]:
            async with httpx.AsyncClient(proxy=proxy, timeout=30, follow_redirects=True) as c:
                return await weibo.list_posts(c, uid, max_pages=max_pages, cookie=self.d.weibo_cookie or None)
        return await self.with_fallback(op, f"list posts {uid}")

    # ------------------------------------------------------------- feed polling
    async def poll_once(self) -> dict[str, int]:
        """Check every enabled feed. First check is a baseline (recorded, not sent);
        later checks upload only unseen posts newer than the date/time watermark."""
        summary = {"feeds": 0, "new_posts": 0, "errors": 0}
        for feed in self.d.store.list_feeds():
            if not feed.get("enabled", True):
                continue
            summary["feeds"] += 1
            uid = feed["uid"]
            try:
                posts = await self._http_list(uid, max_pages=1)
            except Exception as exc:  # noqa: BLE001
                summary["errors"] += 1
                log.error("poll %s failed: %s", uid, redact(exc))
                self.d.store.update_feed(uid, last_error=redact(exc)[:300], last_checked_at=st.utcnow())
                continue
            # Newness is decided by post DATE/TIME, not list position: the API puts a
            # pinned post first regardless of age, so position cannot be trusted.
            # The feed keeps a watermark (latest_post_at + last_post_id = the newest post
            # by (datetime, id) ever seen); an unseen post is "new" only when it is newer
            # than that watermark. Unseen-but-older posts (e.g. newly pinned) are recorded
            # as seen but never uploaded by polling. Unparseable dates fall back to the
            # plain unknown-ID rule.
            baseline = feed.get("last_post_id") is None
            watermark = self._watermark_key(feed)
            listed_max: tuple[datetime, int, str] | None = None
            first_id: str | None = None
            listed_name = ""
            for post in posts:
                is_new = self.d.store.save_post(post)
                if first_id is None:
                    first_id = post.post_id
                if not listed_name and post.screen_name:
                    listed_name = post.screen_name
                key = self._post_sort_key(post)
                if key is not None and (listed_max is None or key > listed_max):
                    listed_max = key
                if is_new and not baseline:
                    if key is None or watermark is None or key > watermark:
                        self.enqueue_post(post)
                        summary["new_posts"] += 1
                    else:
                        log.info("poll %s: unseen post %s (%s) is older than the latest seen - "
                                 "skipping upload (pinned old post?)", uid, post.post_id, post.created_at)
            update: dict[str, Any] = {"last_checked_at": st.utcnow(), "last_error": None}
            if listed_name and listed_name != feed.get("screen_name"):
                update["screen_name"] = listed_name
            if listed_max is not None and (watermark is None or listed_max > watermark):
                update["latest_post_at"] = listed_max[0].isoformat()
                update["last_post_id"] = listed_max[2]
            elif feed.get("last_post_id") is None and first_id:
                # No parseable dates in this listing: legacy behaviour (first-listed +
                # unknown-ID rule) so the baseline flag still gets set.
                update["last_post_id"] = first_id
            self.d.store.update_feed(uid, **update)
        return summary

    @staticmethod
    def _post_sort_key(post: weibo.Post) -> tuple[datetime, int, str] | None:
        """Newest-first key: (post datetime, len(id), id). Numeric Weibo ids order
        correctly by (length, lex); same-second posts order by id. None if the
        post's created_at cannot be parsed."""
        dt = weibo.parse_post_datetime(post.created_at)
        if dt is None:
            return None
        return (dt, len(post.post_id), post.post_id)

    @staticmethod
    def _watermark_key(feed: dict[str, Any]) -> tuple[datetime, int, str] | None:
        """The feed's stored latest-seen key (latest_post_at ISO + last_post_id), or None."""
        raw = feed.get("latest_post_at")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        pid = str(feed.get("last_post_id") or "")
        return (dt, len(pid), pid)

    def enqueue_post(self, post: weibo.Post) -> None:
        if post.text_raw.strip():
            self.d.store.enqueue(post.uid, post.post_id, "text", {"post_url": post.url})
        if post.image_urls:
            self.d.store.enqueue(post.uid, post.post_id, "images", {"post_url": post.url, "image_urls": post.image_urls,
                                                                  "sent_images": 0})
        if post.has_video:
            self.d.store.enqueue(post.uid, post.post_id, "resolve", {"post_url": post.url})

    async def redo_feed(self, feed: dict[str, Any], force: bool = False, scope: str = "missing",
                        max_pages: int = 50) -> dict[str, Any]:
        """Paginate the feed history, enqueue missing work, then requeue per scope.

        scope: "missing" (failed/blocked/missing only, done untouched), "all" (force: re-send
        everything), "videos" (force for video jobs only; text/images untouched).
        """
        uid = feed["uid"]
        if scope == "all":
            force = True
        posts = await self._http_list(uid, max_pages=max_pages)
        added = 0
        feed_name = ""
        for post in posts:
            self.d.store.save_post(post)
            if not feed_name and post.screen_name:
                feed_name = post.screen_name
            before = self.d.store.jobs_for_post(uid, post.post_id)
            if scope == "videos":
                if post.has_video:
                    self.d.store.enqueue(post.uid, post.post_id, "resolve", {"post_url": post.url})
            else:
                self.enqueue_post(post)
            after = self.d.store.jobs_for_post(uid, post.post_id)
            added += max(0, len(after) - len(before))
        if feed_name:
            self.d.store.update_feed(uid, screen_name=feed_name)
        counts = self.d.store.requeue_for_redo(uid, force=force, videos_only=(scope == "videos"))
        return {"posts_scanned": len(posts), "jobs_added": added, "scope": scope, **counts}

    # ------------------------------------------------------------- job processing
    async def run_once(self) -> bool:
        if self.draining:
            return False
        job = self.d.store.claim_job(self.worker_id)
        if job is None:
            return False
        self.busy = True
        try:
            await self.process(job)
        finally:
            self.busy = False
        return True

    async def process(self, job: dict[str, Any]) -> None:
        jid = job["_id"]
        kind = job["kind"]
        try:
            if kind == "text":
                await self._do_text(job)
            elif kind == "images":
                await self._do_images(job)
            elif kind == "resolve":
                await self._do_resolve(job)
            elif kind.startswith("video:"):
                await self._do_video(job)
            else:
                raise RuntimeError(f"unknown job kind {kind}")
        except LargeFileBackendUnavailable as exc:
            self.d.store.mark_blocked(jid, str(exc), owner=self.worker_id)
            log.warning("job %s blocked: %s", jid, exc)
        except (TelegramError, FileTooLargeForBotApi) as exc:
            if getattr(exc, "permanent", False):
                self.d.store.mark_blocked(jid, redact(exc), owner=self.worker_id)
            else:
                self.d.store.mark_failed(jid, redact(exc), job.get("attempts", 1), owner=self.worker_id)
            log.warning("job %s telegram error: %s", jid, redact(exc))
        except Exception as exc:  # noqa: BLE001
            self.d.store.mark_failed(jid, redact(exc), job.get("attempts", 1), owner=self.worker_id)
            log.exception("job %s failed: %s", jid, redact(exc))

    def _target_lang(self) -> str:
        """Owner-chosen translation language (/tra), persisted in the state store."""
        try:
            return str(self.d.store.get_setting("translate_to", "") or "")
        except Exception:  # noqa: BLE001 - a broken setting must never block uploads
            return ""

    async def _maybe_translate(self, text: str, *, html: bool) -> str:
        """Translate post text to the /tra language when one is set.

        Best-effort: tries direct then saved proxies (same as other fetches) and
        falls back to the original text on any failure, so posts are never lost
        because the translation endpoint is unreachable.
        """
        target = self._target_lang()
        if not target or not text.strip():
            return text

        async def op(proxy: str | None) -> str:
            if html:
                return await translator.translate_html(text, target, proxy=proxy)
            return await translator.translate_text(text, target, proxy=proxy)

        try:
            result = await self.with_fallback(op, f"translate post to {target}")
        except Exception as exc:  # noqa: BLE001
            # Remember the failure so /about and /tra can show it (the post itself
            # still goes out in the original language, never lost).
            try:
                self.d.store.set_setting(
                    "translate_last_error",
                    f"to {target} at {st.utcnow()}: {type(exc).__name__}: {str(exc)[:140]}")
            except Exception:  # noqa: BLE001
                pass
            log.warning("translation to %s failed, sending original text: %s", target, redact(exc))
            return text
        try:
            if self.d.store.get_setting("translate_last_error", ""):
                self.d.store.set_setting("translate_last_error", "")
        except Exception:  # noqa: BLE001
            pass
        return result

    async def _source_name(self, post: dict[str, Any]) -> str:
        """Monitored account's display name (translated per /tra), or "" if unknown.

        Falls back to the feed's stored name for posts saved before names were captured.
        """
        name = str(post.get("screen_name") or "")
        if not name and post.get("uid"):
            try:
                feed = self.d.store.feed_by_uid(str(post["uid"])) or {}
                name = str(feed.get("screen_name") or "")
            except Exception:  # noqa: BLE001 - attribution is best-effort
                name = ""
        if not name:
            return ""
        return await self._maybe_translate(name, html=False)

    async def _source_footer(self, post: dict[str, Any]) -> str:
        """Text-post footer: source line + date line (each only when known)."""
        lines: list[str] = []
        name = await self._source_name(post)
        if name:
            lines.append(f"📡 {name}")
        label = weibo.post_date_label(str(post.get("created_at_weibo") or post.get("created_at") or ""))
        if label:
            lines.append(f"📅 {label}")
        return ("\n\n" + "\n".join(lines)) if lines else ""

    async def _do_text(self, job: dict[str, Any]) -> None:
        post = self.d.store.get_post(job["uid"], job["post_id"])
        parse_mode = post.get("text_parse_mode") or None
        raw_text = await self._maybe_translate(post["text_raw"], html=(parse_mode == "HTML"))
        # Attribution + date footer ("📡 <source>" / "📅 26 Dec 2026") so it's obvious
        # which account and which date every post belongs to.
        full_text = raw_text + await self._source_footer(post)
        # HTML-derived posts (links embedded as in the original) need tag-safe splitting;
        # plain text_raw posts are kept as-is apart from the date footer.
        chunks = (weibo.split_telegram_html(full_text) if parse_mode == "HTML"
                  else weibo.split_text_exact(full_text))
        sent = int(job.get("sent_chunks", 0))
        ids = list(job.get("tg_message_ids", []))
        for i in range(sent, len(chunks)):
            msg_ids = await self.d.tg.send_texts(self.d.channel_id, [chunks[i]], parse_mode=parse_mode)
            ids.extend(msg_ids)
            self.d.store.update_job(job["_id"], self.worker_id, sent_chunks=i + 1,
                                    total_chunks=len(chunks), tg_message_ids=ids)
        self.d.store.update_job(job["_id"], self.worker_id, status=st.DONE, tg_message_ids=ids,
                                total_chunks=len(chunks),
                                uploaded_at=st.utcnow(), error=None, lease_owner=None, lease_until=None)

    async def _fit_photo(self, path: str) -> str:
        """Downscale an image Telegram sendPhoto would reject (dims/ratio limits).

        Returns the (possibly new) path to send; the caller cleans up both paths.
        Best-effort: any probe/ffmpeg failure falls back to the original file.
        """
        try:
            data = await media.probe(path, self.d.ffprobe)
            stream = next((s for s in (data.get("streams") or []) if s.get("codec_type") == "video"), None)
            if stream is None:
                return path
            target = _photo_target_dims(int(stream.get("width") or 0), int(stream.get("height") or 0))
        except Exception:  # noqa: BLE001 - probing is advisory only
            return path
        if target is None:
            return path
        fd, out = tempfile.mkstemp(dir=self.d.download_dir, suffix=".jpg")
        os.close(fd)
        try:
            code, _o, _e = await media._run(
                [self.d.ffmpeg, "-y", "-v", "error", "-i", path, "-frames:v", "1",
                 "-vf", f"scale={target[0]}:{target[1]}", "-q:v", "3", out], timeout=120)
            if code != 0 or not os.path.getsize(out):
                _rm(out)
                return path
        except Exception:  # noqa: BLE001
            _rm(out)
            return path
        return out

    async def _do_images(self, job: dict[str, Any]) -> None:
        urls: list[str] = list(job.get("image_urls") or [])
        sent = int(job.get("sent_images", 0))
        ids = list(job.get("tg_message_ids", []))
        post = self.d.store.get_post(job["uid"], job["post_id"]) or {}
        src_name = await self._source_name(post)
        date_label = weibo.post_date_label(str(post.get("created_at_weibo") or post.get("created_at") or ""))
        caption_lines = ([f"📡 {src_name}"] if src_name else []) + ([f"📅 {date_label}"] if date_label else [])
        for i in range(sent, len(urls)):
            path = await self._download_image(urls[i], job)
            fitted = path
            try:
                fitted = await self._fit_photo(path)
                size = os.path.getsize(fitted)
                # Source + date in the image description (first image only).
                caption = "\n".join(caption_lines) if (i == 0 and caption_lines) else None
                if size <= IMAGE_PHOTO_LIMIT:
                    msg = await self.d.tg.send_photo(self.d.channel_id, fitted, caption=caption)
                else:
                    msg = await self.d.tg.send_document(self.d.channel_id, fitted, caption=caption)
                ids.append(int(msg["message_id"]))
            finally:
                _rm(path)
                if fitted != path:
                    _rm(fitted)
            self.d.store.update_job(job["_id"], self.worker_id, sent_images=i + 1, tg_message_ids=ids)
        self.d.store.update_job(job["_id"], self.worker_id, status=st.DONE, tg_message_ids=ids,
                                uploaded_at=st.utcnow(), error=None, lease_owner=None, lease_until=None)

    async def _download_image(self, url: str, job: dict[str, Any]) -> str:
        if not url.startswith("https://"):
            raise RuntimeError("refusing non-https image url")

        async def op(proxy: str | None) -> bytes:
            async with httpx.AsyncClient(proxy=proxy, timeout=60, follow_redirects=True) as c:
                # sinaimg is a different host: send UA+Referer (hotlink checks), never the login cookie.
                r = await c.get(url, headers={"Referer": "https://weibo.com/", "User-Agent": weibo.MOBILE_UA})
                r.raise_for_status()
                if len(r.content) > BOT_API_UPLOAD_LIMIT:
                    raise RuntimeError("image larger than Bot API limit")
                return r.content
        blob = await self.with_fallback(op, "download image")
        ext = ".png" if url.lower().split("?")[0].endswith(".png") else ".jpg"
        fd, path = tempfile.mkstemp(dir=self.d.download_dir, suffix=ext)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        return path

    async def _do_resolve(self, job: dict[str, Any]) -> None:
        post_url = job["post_url"]

        async def op(proxy: str | None) -> dict[str, Any]:
            return await weibo.extract_formats(post_url, proxy=proxy, cookie=self.d.weibo_cookie or None)

        info = await self.with_fallback(op, "extract formats")
        plan = weibo.enumerate_renditions(info.get("formats") or [])
        if not plan.renditions and not plan.unresolved:
            raise RuntimeError("no video renditions found")
        for r in plan.renditions:
            self.d.store.enqueue(job["uid"], job["post_id"], f"video:{r.key}", {
                "post_url": post_url, "format_id": r.format_id, "label": r.label, "height": r.height,
                "width": r.width, "fps": r.fps, "vcodec": r.vcodec, "acodec": r.acodec,
                "needs_merge": r.needs_merge, "rendition_key": r.key})
        for fid in plan.unresolved:
            key = f"unresolved:{fid}"
            self.d.store.enqueue(job["uid"], job["post_id"], f"video:{key}", {
                "post_url": post_url, "format_id": fid, "label": f"format {fid}", "rendition_key": key})
            self.d.store.mark_blocked(st.job_id(job["uid"], job["post_id"], f"video:{key}"),
                                      f"format {fid} has video but no audio track to pair with")
        self.d.store.update_job(job["_id"], self.worker_id, status=st.DONE, error=None,
                                renditions=[r.describe() for r in plan.renditions], unresolved=plan.unresolved,
                                lease_owner=None, lease_until=None)

    async def _do_video(self, job: dict[str, Any]) -> None:
        jid = job["_id"]
        owner = self.worker_id
        name = f"{job['uid']}_{job['post_id']}_{job['rendition_key'].replace('/', '_')}"
        path = None
        thumb = None
        try:
            if job.get("storage_key"):
                # Resume from durable storage: no re-download needed.
                path = os.path.join(self.d.download_dir, name + ".mp4")
                await self.d.blobs.get(job["storage_key"], path)
                thumb = path + ".jpg"
                if job.get("thumb_key"):
                    await self.d.blobs.get(job["thumb_key"], thumb)
            else:
                self.d.store.update_job(jid, owner, status=st.RUNNING)
                path, thumb, meta = await self._download_and_prepare(job, name)
                key = await self.d.blobs.put(path, os.path.basename(path))
                tkey = await self.d.blobs.put(thumb, os.path.basename(thumb))
                self.d.store.update_job(jid, owner, status=st.DOWNLOADED, storage_key=key, thumb_key=tkey,
                                        size_bytes=meta["size_bytes"], sha256=meta["sha256"],
                                        duration=meta["duration"], width=meta["width"], height=meta["height"],
                                        fps=meta["fps"], codec=meta["vcodec"], audio_codec=meta["acodec"],
                                        faststart=meta["faststart"])
            size = os.path.getsize(path)
            limit = self.d.uploader.max_bytes
            if limit is not None and size > limit:
                # Keep the durable copy so it can be sent once a large-file backend is configured.
                raise LargeFileBackendUnavailable(
                    f"{size / 1048576:.1f} MB exceeds the {limit / 1048576:.0f} MB limit of the configured upload path; "
                    "enable the large-file backend, then /redo")
            self.d.store.update_job(jid, owner, status=st.UPLOADING)
            meta = self.d.store.get_job(jid) or {}
            caption, parse_mode = await self._video_caption(job, meta)
            res = await self.d.uploader.send_video(
                self.d.channel_id, path, duration=int(round(meta.get("duration") or 0)),
                width=int(meta.get("width") or job.get("width") or 0),
                height=int(meta.get("height") or job.get("height") or 0),
                caption=caption, thumb=thumb, parse_mode=parse_mode)
            self.d.store.update_job(jid, owner, status=st.DONE, tg_chat_id=str(self.d.channel_id),
                                    tg_message_id=res.message_id, tg_file_id=res.file_id,
                                    uploaded_at=st.utcnow(), error=None, lease_owner=None, lease_until=None)
            # Upload confirmed: release the durable copy (re-read: keys were written during this run).
            current = self.d.store.get_job(jid) or {}
            if current.get("storage_key"):
                await self.d.blobs.delete(current["storage_key"])
            if current.get("thumb_key"):
                await self.d.blobs.delete(current["thumb_key"])
            self.d.store.update_job(jid, None, storage_key=None, thumb_key=None)
        except LargeFileBackendUnavailable:
            raise
        finally:
            for p in (path, thumb):
                if p:
                    _rm(p)

    async def _video_caption(self, job: dict[str, Any], meta: dict[str, Any]) -> tuple[str, str | None]:
        """Caption like leech bots: ``[720p] <original post text>`` + source link last.

        Links stay embedded (HTML) when the post text was converted from Weibo HTML;
        plain text_raw posts stay plain/exact. Telegram captions are capped at 1024
        UTF-16 units, so the post text is truncated tag-safely to fit.
        """
        post = self.d.store.get_post(job["uid"], job["post_id"]) or {}
        display = str(post.get("text_raw") or "")
        parse_mode = post.get("text_parse_mode") or None
        if display:
            display = await self._maybe_translate(display, html=(parse_mode == "HTML"))
        height = job.get("height") or (meta or {}).get("height") or 0
        if height:
            quality = f"[{int(height)}p]"
        else:
            m = re.match(r"(\d+)p", job.get("label") or "")
            quality = f"[{m.group(1)}p]" if m else "[video]"
        link = str(job.get("post_url") or "")
        src_name = await self._source_name(post)
        date_label = weibo.post_date_label(str(post.get("created_at_weibo") or post.get("created_at") or ""))
        suffix = ((f"\n📡 {src_name}" if src_name else "")
                  + (f"\n📅 {date_label}" if date_label else "")
                  + (f"\n{link}" if link else ""))
        limit = 1024  # Telegram caption limit (UTF-16 code units)
        if parse_mode == "HTML" and display:
            head = quality + " "
            budget = limit - weibo.utf16_len(head) - weibo.utf16_len(suffix)
            body = weibo.truncate_telegram_html(display, max(0, budget))
            caption = (head + body).rstrip() + suffix
            return caption, "HTML"
        budget = limit - weibo.utf16_len(quality) - weibo.utf16_len(suffix) - 1
        body = weibo.truncate_plain(display, max(0, budget)) if display else ""
        caption = f"{quality} {body}".strip()
        caption = f"{caption}{suffix}" if caption else suffix.lstrip("\n")
        return caption, None

    async def _download_and_prepare(self, job: dict[str, Any], name: str) -> tuple[str, str, dict[str, Any]]:
        rendition = weibo.Rendition(
            key=job["rendition_key"], format_id=job["format_id"], width=int(job.get("width") or 0),
            height=int(job.get("height") or 0), fps=float(job.get("fps") or 0), vcodec=str(job.get("vcodec") or ""),
            acodec=str(job.get("acodec") or ""), ext="mp4", tbr=0, needs_merge=bool(job.get("needs_merge")),
            label=str(job.get("label") or ""))

        async def op(proxy: str | None) -> str:
            return await weibo.download_rendition(job["post_url"], rendition, self.d.download_dir, name,
                                                  proxy=proxy, ffmpeg=self.d.ffmpeg,
                                                  cookie=self.d.weibo_cookie or None)
        path = await self.with_fallback(op, f"download {job['rendition_key']}")
        info = await media.verify_video(path, self.d.ffprobe, expected_height=rendition.height or None)
        await media.ensure_faststart(path, self.d.ffmpeg)
        info = await media.verify_video(path, self.d.ffprobe, expected_height=rendition.height or None)
        thumb = path + ".jpg"
        await media.make_thumbnail(path, thumb, info.duration, self.d.ffmpeg)
        meta = info.to_dict()
        meta["size_bytes"] = info.size_bytes
        return path, thumb, meta


def _rm(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
