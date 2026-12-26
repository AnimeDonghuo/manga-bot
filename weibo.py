"""Weibo source: feed-input validation, post listing, dynamic rendition enumeration and yt-dlp download.

Text is never cleaned: ``text_raw`` is stored and sent exactly as Weibo returned it.
"""
from __future__ import annotations

import asyncio
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

UID_RE = re.compile(r"\d{5,20}")
ALLOWED_HOSTS = {"weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn", "www.weibo.cn"}
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
CONTAINER_API = "https://m.weibo.cn/api/container/getIndex"
TELEGRAM_TEXT_LIMIT_UTF16 = 4096


class FeedInputError(ValueError):
    pass


def parse_feed_input(raw: str) -> str:
    """Accept a numeric UID or a Weibo profile URL; return the UID. Rejects everything else."""
    s = (raw or "").strip()
    if UID_RE.fullmatch(s):
        return s
    if len(s) > 300:
        raise FeedInputError("input too long")
    url = s if "://" in s else "https://" + s
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise FeedInputError("not a valid URL") from exc
    if parts.scheme not in ("http", "https"):
        raise FeedInputError("only http(s) Weibo URLs are accepted")
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise FeedInputError("only weibo.com / m.weibo.cn profile URLs are accepted")
    path = parts.path.rstrip("/")
    m = re.fullmatch(r"/(?:u|profile)/(\d{5,20})", path) or re.fullmatch(r"/(\d{5,20})", path)
    if not m:
        raise FeedInputError("URL does not point to a Weibo user profile")
    return m.group(1)


def split_text_exact(text: str, limit: int = TELEGRAM_TEXT_LIMIT_UTF16) -> list[str]:
    """Split text into chunks whose concatenation equals ``text`` exactly.

    Limits are measured in UTF-16 code units, which is how Telegram counts message length.
    Splits prefer a newline, then a space, and never alter any character.
    """
    chunks: list[str] = []
    rest = text
    while _utf16_len(rest) > limit:
        cut = _cut_index(rest, limit)
        chunks.append(rest[:cut])
        rest = rest[cut:]
    if rest or not chunks:
        chunks.append(rest)
    assert "".join(chunks) == text
    return chunks


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _cut_index(s: str, limit: int) -> int:
    # largest prefix length whose UTF-16 length <= limit
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _utf16_len(s[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    cut = max(lo, 1)
    window = s[:cut]
    nl = window.rfind("\n")
    if nl > cut // 2:
        return nl + 1
    sp = window.rfind(" ")
    if sp > cut // 2:
        return sp + 1
    return cut


@dataclass
class Post:
    post_id: str           # numeric mblog id
    bid: str               # short id used in URLs
    uid: str
    created_at: str
    text_raw: str          # exact Weibo text, never modified
    image_urls: list[str] = field(default_factory=list)
    has_video: bool = False

    @property
    def kind(self) -> str:
        if self.has_video:
            return "video"
        if self.image_urls:
            return "image"
        return "text"

    @property
    def url(self) -> str:
        return f"https://weibo.com/{self.uid}/{self.bid}"


def parse_mblog(mblog: dict[str, Any], uid: str) -> Post:
    pics = []
    for pic in mblog.get("pics") or []:
        url = (pic.get("large") or {}).get("url") or pic.get("url")
        if url:
            pics.append(url)
    page_info = mblog.get("page_info") or {}
    has_video = page_info.get("type") == "video" or page_info.get("object_type") == "video"
    return Post(
        post_id=str(mblog["id"]),
        bid=str(mblog.get("bid") or mblog["id"]),
        uid=uid,
        created_at=str(mblog.get("created_at") or ""),
        text_raw=mblog.get("text_raw") if isinstance(mblog.get("text_raw"), str) else str(mblog.get("text") or ""),
        image_urls=pics,
        has_video=has_video,
    )


class WeiboApiError(RuntimeError):
    """Weibo answered but did not return timeline data. The message is shown to the owner."""


def _has_session_cookie(client: httpx.AsyncClient) -> bool:
    return any(c.name == "SUB" for c in client.cookies.jar)


async def visitor_flow(client: httpx.AsyncClient) -> None:
    """Weibo guest session, same exchange yt-dlp uses: genvisitor -> visitor?a=incarnate.

    The second call sets the SUB cookie that the timeline API requires (ok=-100 without it).
    """
    import json as _json
    import random as _random

    fp = _json.dumps({"os": "1", "browser": "Chrome120,0,0,0", "fonts": "undefined",
                      "screenInfo": "1920*1080*24", "plugins": ""}, separators=(",", ":"))
    gen = await client.post("https://passport.weibo.com/visitor/genvisitor",
                            data={"cb": "gen_callback", "fp": fp},
                            headers={"User-Agent": MOBILE_UA, "Referer": "https://passport.weibo.com/"})
    gen.raise_for_status()
    text = gen.text
    payload = _json.loads(text[text.index("(") + 1: text.rindex(")")])
    data = payload.get("data") or {}
    tid = data.get("tid")
    if not tid:
        raise WeiboApiError("guest visitor token missing")
    inc = await client.get("https://passport.weibo.com/visitor/visitor",
                           params={"a": "incarnate", "t": tid, "w": 3 if data.get("new_tid") else 2,
                                   "c": f"{int(data.get('confidence', 100)):03d}", "gc": "",
                                   "cb": "cross_domain", "from": "weibo", "_rand": _random.random()},
                           headers={"User-Agent": MOBILE_UA, "Referer": "https://passport.weibo.com/"})
    inc.raise_for_status()
    # The session cookies are issued for the passport/weibo.com domain. Mirror them onto weibo.cn so the
    # m.weibo.cn timeline API receives them (cookie jars refuse cross-domain Set-Cookie from passport).
    for cookie in list(client.cookies.jar):
        if cookie.name in ("SUB", "SUBP") and cookie.value:
            client.cookies.set(cookie.name, cookie.value, domain=".weibo.cn", path="/")


async def warm_guest(client: httpx.AsyncClient, uid: str) -> None:
    """Visit the profile page, then establish the guest session (SUB cookie) if it is missing."""
    resp = await client.get(f"https://m.weibo.cn/u/{uid}", headers={"User-Agent": MOBILE_UA})
    resp.raise_for_status()
    if not _has_session_cookie(client):
        await visitor_flow(client)


async def fetch_page(client: httpx.AsyncClient, uid: str, since_id: str | None = None) -> tuple[list[Post], str | None]:
    """Fetch one page of a user's timeline. Returns posts and the next since_id (None at the end)."""
    params = {"containerid": f"107603{uid}"}
    if since_id:
        params["since_id"] = since_id
    headers = {"User-Agent": MOBILE_UA, "Referer": f"https://m.weibo.cn/u/{uid}", "X-Requested-With": "XMLHttpRequest"}
    xsrf = client.cookies.get("XSRF-TOKEN")
    if xsrf:
        headers["X-XSRF-TOKEN"] = xsrf
    resp = await client.get(CONTAINER_API, params=params, headers=headers)
    resp.raise_for_status()
    body = resp.json()
    if body.get("ok") != 1:
        msg = str(body.get("msg") or body.get("message") or "no timeline data")
        raise WeiboApiError(f"Weibo timeline API returned ok={body.get('ok')}: {msg[:120]}")
    data = body.get("data") or {}
    posts: list[Post] = []
    for card in data.get("cards") or []:
        mblog = card.get("mblog")
        if isinstance(mblog, dict) and mblog.get("id"):
            posts.append(parse_mblog(mblog, uid))
    next_since = (data.get("cardlistInfo") or {}).get("since_id")
    return posts, str(next_since) if next_since else None


async def list_posts(client: httpx.AsyncClient, uid: str, max_pages: int = 1) -> list[Post]:
    """Newest-first posts across up to ``max_pages`` pages (used by /redo for history)."""
    out: list[Post] = []
    seen: set[str] = set()
    since: str | None = None
    await warm_guest(client, uid)
    for _ in range(max_pages):
        try:
            posts, since = await fetch_page(client, uid, since)
        except WeiboApiError as exc:
            if "ok=-100" not in str(exc) or since is not None:
                raise
            # Session expired or was never issued: establish a fresh guest session and retry once.
            await visitor_flow(client)
            posts, since = await fetch_page(client, uid, since)
        for p in posts:
            if p.post_id not in seen:
                seen.add(p.post_id)
                out.append(p)
        if not since:
            break
    return out


# ---------------------------------------------------------------- renditions

NON_VIDEO_EXT = {"vtt", "srt", "ass", "jpg", "jpeg", "png", "webp", "gif", "mhtml"}


@dataclass(frozen=True)
class Rendition:
    key: str            # stable de-dup key: <height>p<fps>-<codec family>
    format_id: str      # yt-dlp format selector used to download (video, or "video+audio")
    width: int
    height: int
    fps: float
    vcodec: str
    acodec: str
    ext: str
    tbr: float
    needs_merge: bool
    label: str          # human quality label shown in Telegram

    def describe(self) -> dict[str, Any]:
        return {"key": self.key, "format_id": self.format_id, "width": self.width, "height": self.height,
                "fps": self.fps, "vcodec": self.vcodec, "acodec": self.acodec, "needs_merge": self.needs_merge,
                "label": self.label}


@dataclass
class RenditionPlan:
    renditions: list[Rendition]
    unresolved: list[str]  # formats that could not be matched to audio; reported, never silently dropped


def _is_video_format(f: dict[str, Any]) -> bool:
    if f.get("vcodec") in (None, "none"):
        return False
    if (f.get("ext") or "").lower() in NON_VIDEO_EXT:
        return False
    fid = str(f.get("format_id") or "")
    if fid.startswith(("sb", "thumb")) or "subtitle" in str(f.get("format_note") or "").lower():
        return False
    return bool(f.get("height") or f.get("width"))


def enumerate_renditions(formats: list[dict[str, Any]]) -> RenditionPlan:
    """Build the distinct video renditions from yt-dlp ``formats`` (dynamic; nothing is hard-coded).

    Renditions are distinct by (height, fps, video codec family); the highest-bitrate variant wins.
    Video-only formats are paired with the best audio-only format and merged with ffmpeg (stream copy).
    """
    audio_only = [f for f in formats if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")]
    best_audio = max(audio_only, key=lambda f: (f.get("abr") or f.get("tbr") or 0), default=None)

    chosen: dict[str, Rendition] = {}
    unresolved: list[str] = []
    for f in formats:
        if not _is_video_format(f):
            continue
        fid = str(f.get("format_id"))
        height = int(f.get("height") or 0)
        width = int(f.get("width") or 0)
        fps = float(f.get("fps") or 0)
        vcodec = str(f.get("vcodec"))
        family = vcodec.split(".")[0]
        has_audio = f.get("acodec") not in (None, "none")
        if has_audio:
            selector, acodec, needs_merge = fid, str(f.get("acodec")), False
        elif best_audio is not None:
            selector = f"{fid}+{best_audio['format_id']}"
            acodec, needs_merge = str(best_audio.get("acodec")), True
        else:
            unresolved.append(fid)
            continue
        key = f"{height}p{_fps_str(fps)}-{family}"
        tbr = float(f.get("tbr") or 0)
        cand = Rendition(
            key=key, format_id=selector, width=width, height=height, fps=fps, vcodec=vcodec,
            acodec=acodec, ext="mp4", tbr=tbr, needs_merge=needs_merge,
            label=f"{height}p{_fps_str(fps)} {family} ({fid})",
        )
        if key not in chosen or cand.tbr > chosen[key].tbr:
            chosen[key] = cand
    ordered = sorted(chosen.values(), key=lambda r: (r.height, r.fps, r.key))
    return RenditionPlan(renditions=ordered, unresolved=unresolved)


def _fps_str(fps: float) -> str:
    return str(int(fps)) if fps and float(fps).is_integer() else (f"{fps:g}" if fps else "")


def _ydl_options(download_dir: str, outtmpl_name: str, proxy: str | None, ffmpeg: str) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "outtmpl": f"{download_dir}/{outtmpl_name}.%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "merge_output_format": "mp4",
        "ffmpeg_location": ffmpeg,
        "retries": 5,
        "fragment_retries": 5,
        "socket_timeout": 30,
    }
    if proxy:
        opts["proxy"] = proxy
    return opts


async def extract_formats(url: str, proxy: str | None = None) -> dict[str, Any]:
    """Run yt-dlp extraction (no download) and return the info dict. Runs in a thread."""
    import yt_dlp

    def _run() -> dict[str, Any]:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
        if proxy:
            opts["proxy"] = proxy
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    return await asyncio.to_thread(_run)


async def download_rendition(
    url: str, rendition: Rendition, download_dir: str, name: str,
    proxy: str | None = None, ffmpeg: str = "ffmpeg",
    progress: Callable[[str], None] | None = None,
) -> str:
    """Download one rendition with yt-dlp (ffmpeg merges separate streams without re-encoding)."""
    import yt_dlp

    def _run() -> str:
        import glob
        import os
        for stale in glob.glob(f"{download_dir}/{name}.*"):  # never pick up leftovers from an earlier attempt
            os.unlink(stale)
        opts = _ydl_options(download_dir, name, proxy, ffmpeg)
        opts["format"] = rendition.format_id
        if progress:
            opts["progress_hooks"] = [lambda d: progress(str(d.get("status")))]
        with yt_dlp.YoutubeDL(opts) as ydl:
            code = ydl.download([url])
            if code != 0:
                raise RuntimeError("yt-dlp reported an error")
        matches = sorted(glob.glob(f"{download_dir}/{name}.*"))
        matches = [m for m in matches if not m.endswith((".part", ".ytdl"))]
        if not matches:
            raise RuntimeError("download produced no output file")
        return matches[0]

    return await asyncio.to_thread(_run)
