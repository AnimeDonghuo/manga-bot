"""Weibo source: feed-input validation, post listing, dynamic rendition enumeration and yt-dlp download.

Text is never cleaned: ``text_raw`` is stored and sent exactly as Weibo returned it.
"""
from __future__ import annotations

import asyncio
import datetime
import html as _html_lib
import logging
import re
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable

import httpx

log = logging.getLogger("weibo")

UID_RE = re.compile(r"\d{5,20}")
ALLOWED_HOSTS = {"weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn", "www.weibo.cn"}
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
# Desktop Chrome UA for passport.weibo.com and weibo.com routes. Its Chrome version MUST match the
# fingerprint sent to genvisitor ("Chrome120,0,0,0" below): sending an iPhone UA with a Chrome
# fingerprint (or vice versa) makes Weibo score the visit as suspicious (confidence drops/walls).
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
CONTAINER_API = "https://m.weibo.cn/api/container/getIndex"
MYMBLOG_API = "https://weibo.com/ajax/statuses/mymblog"
# Hosts a guest visitor-challenge page may legitimately bounce the client to (JS redirect).
VISITOR_HOSTS = {"m.weibo.cn", "weibo.cn", "visitor.passport.weibo.cn", "passport.weibo.com", "weibo.com"}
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


def utf16_len(s: str) -> int:
    """Length in UTF-16 code units (how Telegram counts message/caption limits)."""
    return _utf16_len(s)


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
    text_raw: str          # exact Weibo text when the API provides it; otherwise Telegram-HTML
                           # converted from the API's HTML `text` field (see text_parse_mode)
    text_parse_mode: str | None = None  # "HTML" when text_raw is Telegram HTML with embedded links
    screen_name: str = ""      # monitored account's display name (user.screen_name), for post attribution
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


_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _date_label_from_ymd(year: int, month: int, day: int) -> str | None:
    if 1 <= month <= 12 and 1 <= day <= 31 and year > 0:
        return f"{day} {_MONTH_ABBR[month - 1]} {year}"
    return None


def parse_post_datetime(created_at: str | None) -> datetime.datetime | None:
    """Parse a post's ``created_at`` into an aware datetime (for date/time ordering).

    Handles the API format (``Sat Dec 26 12:31:00 +0800 2026``) plus ISO and Chinese
    fallbacks. Naive results are treated as UTC. Returns None when unparseable.
    """
    s = (created_at or "").strip()
    if not s:
        return None
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%a %b %d %H:%M:%S %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", s)
    if m:
        try:
            return datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                     int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
                                     tzinfo=datetime.timezone.utc)
        except ValueError:
            return None
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s*(\d{1,2}):(\d{2}))?", s)
    if m:
        try:
            tz = datetime.timezone(datetime.timedelta(hours=8))
            return datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                     int(m.group(4) or 0), int(m.group(5) or 0), tzinfo=tz)
        except ValueError:
            return None
    return None


def post_date_label(created_at: str | None) -> str | None:
    """Human date label for a post, e.g. ``26 Dec 2026`` (normal style, as requested).

    Uses the date as shown by Weibo (its own timezone), not a converted one.
    Returns None when unparseable.
    """
    dt = parse_post_datetime(created_at)
    if dt is None:
        return None
    return _date_label_from_ymd(dt.year, dt.month, dt.day)


def _pic_urls(mblog: dict[str, Any]) -> list[str]:
    """Image URLs from either timeline shape.

    m.weibo.cn cards carry ``pics: [{large: {url}, url}]``; weibo.com ``mymblog`` items carry
    ``pic_ids`` + ``pic_infos: {pid: {largest: {url}}}`` (and sometimes string ``pics``).
    Video entries in ``pic_infos`` are not images and are skipped here.
    """
    pics: list[str] = []
    for pic in mblog.get("pics") or []:
        if isinstance(pic, str):
            if pic:
                pics.append(pic)
            continue
        if not isinstance(pic, dict):
            continue
        large = pic.get("large") if isinstance(pic.get("large"), dict) else {}
        largest = pic.get("largest") if isinstance(pic.get("largest"), dict) else {}
        url = large.get("url") or largest.get("url") or pic.get("url")
        if url:
            pics.append(str(url))
    if pics:
        return pics
    infos = mblog.get("pic_infos") or {}
    if isinstance(infos, dict) and infos:
        for pid in mblog.get("pic_ids") or list(infos):
            info = infos.get(pid)
            if not isinstance(info, dict) or info.get("type") == "video":
                continue
            largest = info.get("largest") if isinstance(info.get("largest"), dict) else {}
            large = info.get("large") if isinstance(info.get("large"), dict) else {}
            url = largest.get("url") or large.get("url") or info.get("url")
            if url:
                pics.append(str(url))
    return pics


def _has_video(mblog: dict[str, Any]) -> bool:
    page_info = mblog.get("page_info") or {}
    if page_info.get("type") == "video" or page_info.get("object_type") == "video" or page_info.get("media_info"):
        return True
    mix = (mblog.get("mix_media_info") or {}).get("items") or []
    if any(isinstance(i, dict) and i.get("type") not in ("pic", None) for i in mix):  # yt-dlp treats non-pic mix media as video
        return True
    infos = mblog.get("pic_infos") or {}
    if isinstance(infos, dict) and any(isinstance(v, dict) and v.get("type") == "video" for v in infos.values()):
        return True
    retweeted = mblog.get("retweeted_status")
    return isinstance(retweeted, dict) and _has_video(retweeted)

class _WeiboHTMLToTelegram(HTMLParser):
    """Convert a Weibo mblog ``text`` HTML body to Telegram-flavoured HTML.

    Keeps links as embedded <a href>text</a> exactly as in the post (topic links, video-card
    links), unwraps spans/other tags to their text, turns emoji <img alt="[x]"> into the alt
    text, <br> into newlines, and escapes everything else so Telegram renders it as text.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._link_stack: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "a":
            href = (attr.get("href") or "").strip()
            if href.startswith("/") and not href.startswith("//"):
                href = "https://m.weibo.cn" + href
            if href.lower().startswith(("http://", "https://")):
                self._link_stack.append(href)
                self.parts.append(f'<a href="{_html_lib.escape(href, quote=True)}">')
            else:
                self._link_stack.append(None)
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "img":
            alt = attr.get("alt")
            if alt:
                self.parts.append(_html_lib.escape(alt, quote=False))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag == "a":
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._link_stack:
            if self._link_stack.pop() is not None:
                self.parts.append("</a>")

    def handle_data(self, data: str) -> None:
        self.parts.append(_html_lib.escape(data, quote=False))


def html_to_telegram_html(raw_html: str) -> str:
    """Weibo HTML ``text`` -> clean Telegram HTML (embedded links, no span/img markup)."""
    parser = _WeiboHTMLToTelegram()
    try:
        parser.feed(raw_html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - converter must never break ingestion; fall back to raw
        return _html_lib.escape(raw_html or "", quote=False)
    text = "".join(parser.parts).replace("\u200b", "")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def html_to_plain_text(raw_html: str) -> str:
    """Weibo HTML (or our Telegram HTML) -> readable plain text: tags stripped, links keep
    their visible text, emoji alt text kept. Used for previews/captions fallback."""
    if "<" not in (raw_html or ""):
        return raw_html or ""
    # Reuse the converter, then drop the <a> tags it kept.
    converter = _WeiboHTMLToTelegram()
    try:
        converter.feed(raw_html)
        converter.close()
    except Exception:  # noqa: BLE001
        return re.sub(r"<[^>]+>", "", raw_html)
    text = "".join(converter.parts).replace("\u200b", "")
    text = re.sub(r"</?a\b[^>]*>", "", text)
    text = _html_lib.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_TAG_TOKEN_RE = re.compile(r"<[^>]+>|[^<]+")


def _tag_name(token: str) -> tuple[str, bool]:
    """(name, is_closing) for a tag token like <a href=..> / </a> / <br>."""
    m = re.match(r"</?\s*([A-Za-z][A-Za-z0-9]*)", token)
    if not m:
        return "", False
    return m.group(1).lower(), token.startswith("</")


def split_telegram_html(html_text: str, limit: int = TELEGRAM_TEXT_LIMIT_UTF16) -> list[str]:
    """Split Telegram HTML into <=limit chunks without breaking tags: chunks are balanced
    (open tags closed at chunk end and reopened at the next chunk start)."""
    tokens = _TAG_TOKEN_RE.findall(html_text or "")
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    stack: list[tuple[str, str]] = []  # (tag name, raw opening token) currently open

    def closing_len(open_stack: list[tuple[str, str]]) -> int:
        return sum(len(name) + 3 for name, _ in open_stack)  # "</name>"

    def flush() -> None:
        nonlocal current, current_len
        if current:
            chunks.append("".join(current) + "".join(f"</{n}>" for n, _ in reversed(stack)))
        current = [raw for _, raw in stack]
        current_len = sum(_utf16_len(raw) for raw in current)

    for token in tokens:
        if token.startswith("<"):
            name, closing = _tag_name(token)
            self_closing = token.rstrip().endswith("/>") or name in ("br", "img", "hr")
            new_stack = list(stack)
            if closing:
                # pop matching open tag (and anything above it, defensively)
                for i in range(len(new_stack) - 1, -1, -1):
                    if new_stack[i][0] == name:
                        del new_stack[i:]
                        break
            elif name and not self_closing:
                new_stack.append((name, token))
            needed = _utf16_len(token) + closing_len(new_stack)
            if current_len + needed > limit and any(_utf16_len(x) for x in current) and len(current) > len(stack):
                flush()
            current.append(token)
            current_len += _utf16_len(token)
            stack = new_stack
        else:
            # text run: hard-split if a single run exceeds the budget
            while token:
                budget = limit - current_len - closing_len(stack)
                if budget <= 0 and len(current) > len(stack):
                    flush()
                    budget = limit - current_len - closing_len(stack)
                if _utf16_len(token) <= budget:
                    current.append(token)
                    current_len += _utf16_len(token)
                    token = ""
                else:
                    cut = _cut_index(token, max(1, budget))
                    piece, token = token[:cut], token[cut:]
                    current.append(piece)
                    current_len += _utf16_len(piece)
                    if token:
                        flush()
    flush_tail = "".join(current)
    if flush_tail or not chunks:
        chunks.append(flush_tail + "".join(f"</{n}>" for n, _ in reversed(stack)))
    return [c for c in chunks if c] or [""]


def truncate_telegram_html(html_text: str, limit: int) -> str:
    """Truncate Telegram HTML to <=limit UTF-16 units, tag-balanced, with a trailing ellipsis."""
    if limit <= 0:
        return ""
    if _utf16_len(html_text or "") <= limit:
        return html_text or ""
    budget = max(0, limit - 1)  # reserve room for the ellipsis
    out: list[str] = []
    stack: list[tuple[str, str]] = []
    used = 0
    for token in _TAG_TOKEN_RE.findall(html_text or ""):
        if token.startswith("<"):
            name, closing = _tag_name(token)
            self_closing = token.rstrip().endswith("/>") or name in ("br", "img", "hr")
            new_stack = list(stack)
            if closing:
                for i in range(len(new_stack) - 1, -1, -1):
                    if new_stack[i][0] == name:
                        del new_stack[i:]
                        break
            elif name and not self_closing:
                new_stack.append((name, token))
            reserve = sum(len(n) + 3 for n, _ in new_stack)
            if used + _utf16_len(token) + reserve > budget:
                break
            out.append(token)
            used += _utf16_len(token)
            stack = new_stack
        else:
            reserve = sum(len(n) + 3 for n, _ in stack)
            room = budget - used - reserve
            if room <= 0:
                break
            if _utf16_len(token) > room:
                token = token[:_cut_index(token, room)]
            out.append(token)
            used += _utf16_len(token)
            if _utf16_len(token) >= room:
                break
    return "".join(out).rstrip() + "…" + "".join(f"</{n}>" for n, _ in reversed(stack))


def truncate_plain(text: str, limit: int) -> str:
    """Truncate plain text to <=limit UTF-16 units with a trailing ellipsis."""
    if limit <= 0:
        return ""
    if _utf16_len(text or "") <= limit:
        return text or ""
    cut = _cut_index(text, max(0, limit - 1))
    return text[:cut].rstrip() + "…"



def parse_mblog(mblog: dict[str, Any], uid: str) -> Post:
    post_id = str(mblog.get("id") or mblog.get("mid") or mblog.get("idstr") or "")
    if not post_id:
        raise ValueError("mblog without id/mid/idstr")
    pics = _pic_urls(mblog)
    if not pics:
        retweeted = mblog.get("retweeted_status")
        if isinstance(retweeted, dict):  # repost of an image post: outer mblog has no pics of its own
            pics = _pic_urls(retweeted)
    raw_text = mblog.get("text_raw") if isinstance(mblog.get("text_raw"), str) else None
    if raw_text:
        # API provided plain text: keep it exactly as before.
        text_raw, text_parse_mode = raw_text, None
    else:
        # No usable text_raw (common on current mobile API): the HTML `text` field is the post.
        # Convert it to clean Telegram HTML with links embedded as in the post, instead of
        # dumping raw <a>/<span> markup into the channel.
        html_text = mblog.get("text") if isinstance(mblog.get("text"), str) else ""
        converted = html_to_telegram_html(html_text) if html_text else ""
        text_raw = converted or (raw_text or "")
        text_parse_mode = "HTML" if converted else None
    user = mblog.get("user") if isinstance(mblog.get("user"), dict) else {}
    return Post(
        post_id=post_id,
        bid=str(mblog.get("bid") or mblog.get("mblogid") or post_id),
        uid=uid,
        screen_name=str(user.get("screen_name") or ""),
        created_at=str(mblog.get("created_at") or ""),
        text_raw=text_raw,
        text_parse_mode=text_parse_mode,
        image_urls=pics,
        has_video=_has_video(mblog),
    )


class WeiboApiError(RuntimeError):
    """Weibo answered but did not return timeline data. The message is shown to the owner."""


def _has_session_cookie(client: httpx.AsyncClient) -> bool:
    return any(c.name == "SUB" for c in client.cookies.jar)


def parse_cookie_header(raw: str) -> dict[str, str]:
    """Parse a Cookie header (with or without a leading ``Cookie:``) into name -> value.

    Values may themselves contain ``=`` (padding) and may be quoted.
    """
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s[len("cookie:"):].strip()
    out: dict[str, str] = {}
    for part in s.split(";"):
        name, sep, value = part.partition("=")
        name = name.strip()
        if not sep or not name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[name] = value
    return out


def apply_login_cookie(client: httpx.AsyncClient, raw: str) -> bool:
    """Install a logged-in browser cookie (WEIBO_COOKIE) on the client for both Weibo hosts.

    The guest visitor tier serves only the latest timeline page (and is rejected outright
    from flagged IPs); a logged-in ``SUB`` is required for deeper pagination and full access.
    Returns True when a cookie was applied; raises WeiboApiError when one was supplied
    without a usable SUB so the mistake is obvious instead of a mysterious ok=-100 loop.
    """
    cookies = parse_cookie_header(raw)
    if not cookies:
        return False
    if not cookies.get("SUB"):
        raise WeiboApiError(
            "WEIBO_COOKIE contains no SUB=...; copy the full Cookie header from a logged-in "
            "m.weibo.cn getIndex request (see README)")
    for domain in (".weibo.cn", ".weibo.com"):
        for name, value in cookies.items():
            if value:
                client.cookies.set(name, value, domain=domain, path="/")
    return True


_COOKIE_ATTRS = {"path", "domain", "expires", "max-age", "secure", "httponly", "samesite",
               "priority", "partitioned"}


def _install_cookies(client: httpx.AsyncClient, cookies: dict[str, str],
                     domains: tuple[str, ...] = (".weibo.cn", ".weibo.com")) -> bool:
    installed = False
    for name, value in cookies.items():
        if not value or name.lower() in _COOKIE_ATTRS or not re.fullmatch(r"[A-Za-z0-9_\-]+", name):
            continue
        for domain in domains:
            client.cookies.set(name, value, domain=domain, path="/")
        installed = True
    return installed


def _harvest_js_cookies(client: httpx.AsyncClient, body: str) -> bool:
    """The mobile visitor-challenge page sets cookies from JavaScript (``document.cookie=...``);
    httpx never runs JS, so harvest those assignments (and bare SUB/SUBP pairs) from the source."""
    found: dict[str, str] = {}
    for assignment in re.findall(r"document\.cookie\s*=\s*[\"']([^\"']+)[\"']", body or ""):
        for name, value in parse_cookie_header(assignment).items():
            if value and name.lower() not in _COOKIE_ATTRS:
                found[name] = value
    for name in ("SUB", "SUBP"):
        if name not in found:
            m = re.search(rf"\b{name}=([^\s;\"']+)", body or "")
            if m:
                found[name] = m.group(1)
    return _install_cookies(client, found) if found else False


def _js_redirect_url(body: str) -> str | None:
    """First JS/meta redirect target on a Weibo host in a visitor-challenge page, if any."""
    patterns = [
        r"location(?:\.href)?\s*=\s*[\"']([^\"']+)[\"']",
        r"location\.replace\(\s*[\"']([^\"']+)[\"']",
        r"url\s*=\s*(https?://[^\s\"'<>]+)",
    ]
    for pat in patterns:
        for url in re.findall(pat, body or ""):
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            if host in VISITOR_HOSTS:
                return url
    return None


def _has_cookie_for(client: httpx.AsyncClient, suffix: str) -> bool:
    return any(c.name == "SUB" and c.value and (c.domain or "").lstrip(".").endswith(suffix)
               for c in client.cookies.jar)


def _parse_jsonp_data(text: str) -> dict[str, Any]:
    import json as _json

    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {}
    try:
        payload = _json.loads(m.group(0))
    except ValueError:
        return {}
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else {}


async def _genvisitor2(client: httpx.AsyncClient, url: str, referer: str, ua: str,
                       return_url: str) -> dict[str, str]:
    """One ``genvisitor2`` mint (current visitor system, replaces the legacy genvisitor flow).

    Returns SUB/SUBP from the JSONP body and/or fresh Set-Cookie values; {} on any failure.
    """
    before = {(c.name, c.value) for c in client.cookies.jar}
    try:
        resp = await client.post(url, data={"cb": "visitor_gray_callback", "tid": "", "from": "weibo",
                                            "ver": "20250916", "webdriver": "false",
                                            "return_url": return_url},
                                 headers={"User-Agent": ua, "Referer": referer})
    except httpx.HTTPError:
        return {}
    if resp.status_code >= 400:
        return {}
    out: dict[str, str] = {}
    data = _parse_jsonp_data(resp.text)
    for key, upper in (("sub", "SUB"), ("subp", "SUBP")):
        if data.get(key):
            out[upper] = str(data[key])
    for c in client.cookies.jar:  # one-call mint may also Set-Cookie directly
        if c.name in ("SUB", "SUBP") and c.value and (c.name, c.value) not in before:
            out.setdefault(c.name, c.value)
    return out


async def _crossdomain(client: httpx.AsyncClient, visitor_url: str, sub: str, subp: str,
                       original_url: str, ua: str) -> None:
    """Activate a genvisitor2 pair (gallery-dl's current flow): visitor?a=crossdomain binds the
    pair to this session/origin. Best-effort: body-installed cookies already work if this fails."""
    import random as _random

    try:
        await client.get(visitor_url, params={"a": "crossdomain", "sp": subp, "s": sub, "from": "weibo",
                                              "_rand": _random.random(), "url": original_url},
                         headers={"User-Agent": ua, "Referer": original_url})
    except httpx.HTTPError:
        pass


async def mobile_visitor_flow(client: httpx.AsyncClient, uid: str) -> bool:
    """Mobile-realm guest mint via ``visitor.passport.weibo.cn/visitor/genvisitor2``.

    This is the visitor tier that serves the LATEST timeline page (text/images/video of the
    newest posts) without any account. Deeper pages are login-gated for guests (handled by
    graceful pagination in ``_list_mobile``); a flagged IP (datacenter) may reject even page 1,
    which is what proxies / WEIBO_COOKIE are for.
    """
    profile = f"https://m.weibo.cn/u/{uid}"
    got = await _genvisitor2(client, "https://visitor.passport.weibo.cn/visitor/genvisitor2",
                             profile, MOBILE_UA, "https://m.weibo.cn/")
    if got.get("SUB"):
        _install_cookies(client, got)
    if got.get("SUB") and got.get("SUBP"):
        await _crossdomain(client, "https://visitor.passport.weibo.cn/visitor/visitor",
                           got["SUB"], got["SUBP"], profile, MOBILE_UA)
    # Success means THIS mint produced a fresh SUB (a stale one from an earlier flow sitting
    # in the jar must not suppress the legacy fallback in _refresh_guest_session).
    return bool(got.get("SUB"))


async def _refresh_guest_session(client: httpx.AsyncClient, uid: str) -> bool:
    """Best-effort fresh guest session: mobile genvisitor2 first, legacy v1 flow as fallback.
    Never raises: a failed mint must not mask the real timeline error."""
    try:
        if await mobile_visitor_flow(client, uid):
            return True
    except Exception:  # noqa: BLE001 - mint helpers already swallow HTTP errors
        pass
    try:
        await visitor_flow(client)
    except Exception:  # noqa: BLE001
        return _has_session_cookie(client)
    return _has_cookie_for(client, "weibo.cn")


async def visitor_flow(client: httpx.AsyncClient) -> None:
    """Legacy (v1) guest session, same exchange yt-dlp uses: genvisitor -> visitor?a=incarnate.

    Superseded by ``genvisitor2`` for timelines (see ``mobile_visitor_flow``); kept as a
    fallback and for the weibo.com routes (single posts / video extraction) it still serves.
    """
    import json as _json
    import random as _random

    fp = _json.dumps({"os": "1", "browser": "Chrome120,0,0,0", "fonts": "undefined",
                      "screenInfo": "1920*1080*24", "plugins": ""}, separators=(",", ":"))
    gen = await client.post("https://passport.weibo.com/visitor/genvisitor",
                            data={"cb": "gen_callback", "fp": fp},
                            headers={"User-Agent": DESKTOP_UA, "Referer": "https://passport.weibo.com/"})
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
                           headers={"User-Agent": DESKTOP_UA, "Referer": "https://passport.weibo.com/"})
    inc.raise_for_status()
    # The session cookies are issued for the passport/weibo.com domain. Mirror them onto weibo.cn so the
    # m.weibo.cn timeline API receives them (cookie jars refuse cross-domain Set-Cookie from passport).
    for cookie in list(client.cookies.jar):
        if cookie.name in ("SUB", "SUBP") and cookie.value:
            client.cookies.set(cookie.name, cookie.value, domain=".weibo.cn", path="/")


async def warm_guest(client: httpx.AsyncClient, uid: str) -> None:
    """Establish a guest (visitor-tier) session for the mobile timeline, best-effort.

    Real browsers visiting the profile follow a JS visitor-challenge that sets SUB/SUBP and
    bounces back to the profile; httpx does neither, so we harvest ``document.cookie``
    assignments from the page source and follow the JS redirect ourselves (Weibo hosts only,
    bounded hops), then fall back to the genvisitor2 mint if still no SUB for weibo.cn.

    Callers with a logged-in WEIBO_COOKIE skip this entirely: the profile page can redirect to a
    visitor-challenge page whose cookies must never overwrite the login SUB.
    """
    profile = f"https://m.weibo.cn/u/{uid}"
    try:
        resp = await client.get(profile, headers={"User-Agent": MOBILE_UA})
    except httpx.HTTPError:
        resp = None
    if resp is not None:
        _harvest_js_cookies(client, resp.text)
        target = _js_redirect_url(resp.text)
        hops = 0
        while target and hops < 2:  # bounce back like a browser (also picks up cookies the profile sets)
            hops += 1
            try:
                resp = await client.get(target, headers={"User-Agent": MOBILE_UA})
            except httpx.HTTPError:
                break
            _harvest_js_cookies(client, resp.text)
            target = _js_redirect_url(resp.text)
    if not _has_cookie_for(client, "weibo.cn"):
        await _refresh_guest_session(client, uid)


async def fetch_page(client: httpx.AsyncClient, uid: str, since_id: str | None = None) -> tuple[list[Post], str | None]:
    """Fetch one page of a user's timeline. Returns posts and the next since_id (None at the end)."""
    params = {"containerid": f"107603{uid}"}
    if since_id:
        params["since_id"] = since_id
    headers = {"User-Agent": MOBILE_UA, "Referer": f"https://m.weibo.cn/u/{uid}",
               "X-Requested-With": "XMLHttpRequest", "MWeibo-Pwa": "1"}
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


async def fetch_desktop_page(client: httpx.AsyncClient, uid: str, page: int = 1,
                             since_id: str | None = None) -> tuple[list[Post], str | None]:
    """One page of the desktop timeline (``weibo.com/ajax/statuses/mymblog``).

    Same mblog objects as the mobile API, in ``data.list`` instead of ``data.cards[]``;
    pagination is page-number based with a ``since_id`` cursor (empty string = last page).
    """
    params: dict[str, Any] = {"uid": uid, "page": page, "feature": 0}
    if since_id:
        params["since_id"] = since_id
    headers = {"User-Agent": DESKTOP_UA, "Referer": f"https://weibo.com/u/{uid}",
               "X-Requested-With": "XMLHttpRequest"}
    xsrf = client.cookies.get("XSRF-TOKEN")
    if xsrf:
        headers["X-XSRF-TOKEN"] = xsrf
    resp = await client.get(MYMBLOG_API, params=params, headers=headers)
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:  # 403 = "please log in" wall on this route
        raise WeiboApiError(f"desktop timeline API HTTP {exc.response.status_code} (login required)") from exc
    body = resp.json()
    if body.get("ok") != 1:
        msg = str(body.get("msg") or body.get("message") or "no timeline data")
        raise WeiboApiError(f"desktop timeline API returned ok={body.get('ok')}: {msg[:120]}")
    data = body.get("data") or {}
    posts: list[Post] = []
    for mblog in data.get("list") or []:
        if isinstance(mblog, dict) and (mblog.get("id") or mblog.get("mid") or mblog.get("idstr")):
            posts.append(parse_mblog(mblog, uid))
    next_since = data.get("since_id")
    return posts, str(next_since) if next_since else None


def _is_auth_wall(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (401, 403, 418, 429, 432)
    return "ok=-100" in str(exc)


async def _list_mobile(client: httpx.AsyncClient, uid: str, max_pages: int, logged_in: bool) -> list[Post]:
    out: list[Post] = []
    seen: set[str] = set()
    since: str | None = None
    refreshed = False
    for _ in range(max_pages):
        try:
            posts, since = await fetch_page(client, uid, since)
        except (WeiboApiError, httpx.HTTPStatusError) as exc:
            if not logged_in and not out and _is_auth_wall(exc) and not refreshed:
                # Guest session expired/never issued (or server wants a fresh one per call):
                # mint a fresh visitor session and retry this page once.
                # (Never done with a login cookie: a guest SUB would overwrite the login SUB.)
                refreshed = True
                await _refresh_guest_session(client, uid)
                posts, since = await fetch_page(client, uid, since)
            elif out:
                # Visitor tier serves the latest page only; deeper pages are login-gated.
                # Return what we have instead of failing the whole listing (polling only
                # needs the latest page; /redo in guest mode gets the newest posts).
                log.warning("timeline %s: further pages walled off (%s); returning %d latest posts. "
                            "Set WEIBO_COOKIE for full history.", uid, _route_error(exc, "mobile"), len(out))
                return out
            else:
                raise
        for p in posts:
            if p.post_id not in seen:
                seen.add(p.post_id)
                out.append(p)
        if not since:
            break
    return out


async def _list_desktop(client: httpx.AsyncClient, uid: str, max_pages: int) -> list[Post]:
    out: list[Post] = []
    seen: set[str] = set()
    since: str | None = None
    for page in range(1, max_pages + 1):
        try:
            posts, since = await fetch_desktop_page(client, uid, page=page, since_id=since)
        except (WeiboApiError, httpx.HTTPStatusError) as exc:
            if not out:
                raise
            log.warning("desktop timeline %s: page %d walled off (%s); returning %d posts so far.",
                        uid, page, _route_error(exc, "desktop"), len(out))
            return out
        for p in posts:
            if p.post_id not in seen:
                seen.add(p.post_id)
                out.append(p)
        if not since:
            break
    return out


def _route_error(exc: Exception, route: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{route} timeline API HTTP {exc.response.status_code}"
    return str(exc)[:160]


async def list_posts(client: httpx.AsyncClient, uid: str, max_pages: int = 1,
                     cookie: str | None = None) -> list[Post]:
    """Newest-first posts across up to ``max_pages`` pages (used by /redo for history).

    With ``cookie`` (a logged-in WEIBO_COOKIE containing SUB=...) the login session is used
    as-is and the guest visitor flow is never allowed to overwrite it. The mobile container
    API is tried first; on failure the desktop mymblog route is tried with the same session.
    Without a cookie, a guest visitor-tier session is established (genvisitor2): it serves
    the latest timeline page — all that polling needs — while deeper pages are login-gated
    (handled gracefully: the latest posts are returned). From a flagged IP (e.g. a datacenter)
    even page 1 may be walled; then a proxy (see /addproxy) or WEIBO_COOKIE is needed, and the
    error message says so.
    """
    logged_in = apply_login_cookie(client, cookie) if cookie else False
    if not logged_in:
        try:
            await warm_guest(client, uid)
        except httpx.HTTPError:
            # Profile warm-up is best-effort (a flagged IP can 403/432 it); the route attempts
            # below surface the real error if they fail too.
            pass
    try:
        return await _list_mobile(client, uid, max_pages, logged_in)
    except (WeiboApiError, httpx.HTTPStatusError) as mobile_exc:
        try:
            return await _list_desktop(client, uid, max_pages)
        except (WeiboApiError, httpx.HTTPStatusError) as desktop_exc:
            hint = ("WEIBO_COOKIE appears expired or invalid; copy a fresh Cookie header from a "
                    "logged-in m.weibo.cn getIndex request (see README)"
                    if logged_in else
                    "guest access was rejected from this IP: add a clean proxy via /addproxy or the "
                    "dashboard, or set WEIBO_COOKIE to a logged-in browser Cookie header containing "
                    "SUB=... (see README)")
            raise WeiboApiError(
                f"timeline unavailable: mobile: {_route_error(mobile_exc, 'mobile')}; "
                f"desktop: {_route_error(desktop_exc, 'desktop')}. {hint}") from None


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


def _yt_headers(cookie: str | None = None) -> dict[str, str]:
    """HTTP headers for yt-dlp's Weibo extractor.

    The desktop Chrome UA matters: yt-dlp derives its genvisitor fingerprint browser string
    from this UA, so UA and fingerprint stay consistent (yt-dlp's own visitor flow then works
    for the weibo.com single-post routes). A logged-in WEIBO_COOKIE, when configured, is sent
    as-is so statuses/show answers directly instead of bouncing through the guest flow.
    """
    headers = {"User-Agent": DESKTOP_UA, "Referer": "https://weibo.com/"}
    if cookie:
        parsed = parse_cookie_header(cookie)
        if parsed.get("SUB"):
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in parsed.items() if v)
    return headers


def _ydl_options(download_dir: str, outtmpl_name: str, proxy: str | None, ffmpeg: str,
                 cookie: str | None = None) -> dict[str, Any]:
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
        "http_headers": _yt_headers(cookie),
    }
    if proxy:
        opts["proxy"] = proxy
    return opts


async def extract_formats(url: str, proxy: str | None = None, cookie: str | None = None) -> dict[str, Any]:
    """Run yt-dlp extraction (no download) and return the info dict. Runs in a thread."""
    import yt_dlp

    def _run() -> dict[str, Any]:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
                "http_headers": _yt_headers(cookie)}
        if proxy:
            opts["proxy"] = proxy
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    return await asyncio.to_thread(_run)


async def download_rendition(
    url: str, rendition: Rendition, download_dir: str, name: str,
    proxy: str | None = None, ffmpeg: str = "ffmpeg",
    progress: Callable[[str], None] | None = None, cookie: str | None = None,
) -> str:
    """Download one rendition with yt-dlp (ffmpeg merges separate streams without re-encoding)."""
    import yt_dlp

    def _run() -> str:
        import glob
        import os
        for stale in glob.glob(f"{download_dir}/{name}.*"):  # never pick up leftovers from an earlier attempt
            os.unlink(stale)
        opts = _ydl_options(download_dir, name, proxy, ffmpeg, cookie=cookie)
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
