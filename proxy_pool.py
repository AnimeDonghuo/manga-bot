"""Proxy pool: check proxies from a file and persist only the ones that really work.

Usage:
    python proxy_pool.py check --proxy-file proxies.txt [--pool proxy_pool.json] [--test-uid 7453780346]

A proxy is saved only if it (1) loads the Weibo page, (2) returns latest-post API data, and
(3) downloads actual bytes of the latest video. Failures are reported with credentials redacted.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from redact import redact, redact_proxy
from weibo import MOBILE_UA, list_posts

SUPPORTED_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")
VIDEO_PROBE_BYTES = 256 * 1024


class ProxyFormatError(ValueError):
    pass


def normalize_proxy(line: str) -> str:
    s = line.strip()
    parts = urlsplit(s)
    if parts.scheme not in SUPPORTED_SCHEMES:
        raise ProxyFormatError(f"unsupported or missing scheme in '{redact_proxy(s)}'")
    if not parts.hostname or not parts.port:
        raise ProxyFormatError(f"proxy needs host and port: '{redact_proxy(s)}'")
    if not (1 <= parts.port <= 65535):
        raise ProxyFormatError("port out of range")
    return s


def load_proxy_file(path: str) -> list[str]:
    proxies: list[str] = []
    seen: set[str] = set()
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            try:
                url = normalize_proxy(line)
            except ProxyFormatError as exc:
                print(f"line {lineno}: {exc}", file=sys.stderr)
                continue
            if url not in seen:
                seen.add(url)
                proxies.append(url)
    return proxies


def load_pool(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return [normalize_proxy(p["url"]) for p in data.get("proxies", []) if isinstance(p, dict) and p.get("url")]


def save_pool(path: str, verified: list[dict]) -> None:
    """Write the pool atomically with owner-only permissions (0600)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".proxy_pool.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"proxies": verified}, fh, indent=2)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


@dataclass
class CheckResult:
    proxy: str
    ok: bool
    stage: str
    error: str = ""

    def safe_line(self) -> str:
        status = "OK  " if self.ok else "FAIL"
        return f"{status} {redact_proxy(self.proxy)} stage={self.stage}" + (f" error={self.error}" if self.error else "")


async def check_proxy(proxy: str, test_uid: str, cookie: str | None = None) -> CheckResult:
    """Run the three-stage check. Any failure returns a CheckResult with ok=False."""
    secrets = tuple(s for s in (proxy, cookie or "") if s)
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=30, follow_redirects=True,
                                     headers={"User-Agent": MOBILE_UA}) as client:
            # Stage 1: Weibo page
            page = await client.get("https://m.weibo.cn/")
            if page.status_code >= 400:
                return CheckResult(proxy, False, "weibo_page", f"HTTP {page.status_code}")
            # Stage 2: latest-post API (needs WEIBO_COOKIE from the env, like the bot itself)
            try:
                posts = await list_posts(client, test_uid, max_pages=1, cookie=cookie)
            except Exception as exc:  # noqa: BLE001 - reported redacted
                return CheckResult(proxy, False, "latest_post_api", redact(exc, secrets)[:300])
            if not posts:
                return CheckResult(proxy, False, "latest_post_api", "no posts returned")
            # Stage 3: actual latest video bytes
            video_post = next((p for p in posts if p.has_video), None)
            if video_post is None:
                return CheckResult(proxy, False, "latest_video", "no video post on first page")
            url = await _first_video_url(video_post.url, proxy, cookie=cookie)
            if not url:
                return CheckResult(proxy, False, "latest_video", "no video format url")
            got = 0
            async with client.stream("GET", url, headers={"Referer": "https://weibo.com/"}) as resp:
                if resp.status_code not in (200, 206):
                    return CheckResult(proxy, False, "latest_video", f"HTTP {resp.status_code}")
                async for chunk in resp.aiter_bytes():
                    got += len(chunk)
                    if got >= VIDEO_PROBE_BYTES:
                        break
            if got == 0:
                return CheckResult(proxy, False, "latest_video", "zero bytes")
            return CheckResult(proxy, True, "all")
    except Exception as exc:  # noqa: BLE001
        return CheckResult(proxy, False, "connect", redact(type(exc).__name__ + ": " + str(exc), (proxy,))[:200])


async def _first_video_url(post_url: str, proxy: str, cookie: str | None = None) -> str | None:
    from weibo import extract_formats

    info = await extract_formats(post_url, proxy=proxy, cookie=cookie)
    formats = [f for f in info.get("formats") or [] if f.get("vcodec") not in (None, "none") and f.get("url")]
    if not formats:
        return None
    return str(min(formats, key=lambda f: f.get("height") or 10**9)["url"])


async def check_all(proxies: list[str], test_uid: str, cookie: str | None = None) -> list[CheckResult]:
    results = []
    for p in proxies:
        results.append(await check_proxy(p, test_uid, cookie=cookie))
    return results


def _cmd_check(args: argparse.Namespace) -> int:
    proxies = load_proxy_file(args.proxy_file)
    if not proxies:
        print("no valid proxies in file", file=sys.stderr)
        return 1
    results = asyncio.run(check_all(proxies, args.test_uid, cookie=os.environ.get("WEIBO_COOKIE") or None))
    verified = [{"url": r.proxy, "checked_stages": ["weibo_page", "latest_post_api", "latest_video"]}
                for r in results if r.ok]
    for r in results:
        print(r.safe_line())
    save_pool(args.pool, verified)
    print(f"saved {len(verified)}/{len(results)} working proxies to {args.pool} (mode 600)")
    return 0 if verified else 2


class ProxySelector:
    """Direct connection first; saved proxies only when direct access fails.

    Saved proxies come from the verified file pool (``proxy_pool.json``) plus any extra
    ones supplied by ``extra`` (in production: MongoDB-backed proxies added via the
    Telegram bot or the dashboard, so they survive redeploys on ephemeral disks).
    """

    def __init__(self, pool_file: str, extra=None):
        self.pool_file = pool_file
        self._extra = extra  # callable returning saved proxy URLs, or None

    def candidates(self) -> list[str | None]:
        out: list[str | None] = [None]
        seen: set[str] = set()
        pools: list[str] = []
        try:
            pools.extend(load_pool(self.pool_file))
        except Exception:  # noqa: BLE001 - a broken pool file must not take polling down
            pass
        if self._extra is not None:
            try:
                pools.extend(self._extra() or [])
            except Exception:  # noqa: BLE001 - Mongo hiccup: fall back to direct/file pool
                pass
        for proxy in pools:
            if proxy and proxy not in seen:
                seen.add(proxy)
                out.append(proxy)
        return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="proxy_pool.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check", help="verify proxies and save working ones")
    chk.add_argument("--proxy-file", default="proxies.txt")
    chk.add_argument("--pool", default=os.environ.get("WEIBO_PROXY_POOL", "proxy_pool.json"))
    chk.add_argument("--test-uid", default="7453780346")
    chk.set_defaults(func=_cmd_check)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
