"""Owner-only Telegram command router. Every command is gated by OWNER_USER_ID before any work or data access."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

import weibo
from proxy_pool import ProxyFormatError, check_proxy, normalize_proxy, redact_proxy
from redact import redact

log = logging.getLogger("bot")
APP_VERSION = "1.0.0"
MAX_FEEDS = 100
MAX_ADD_PER_CALL = 20
REPLY_LIMIT = 3800

HELP_TEXT = """Commands (owner only):
/start - welcome and quick status
/help - this help
/ping - liveness check
/rss - list feeds with numeric IDs
/addrss <uid-or-url> [more] - add Weibo feeds
/remrss <id> [more] - remove feeds by numeric ID
/about - version and owner information
/stats - feeds, posts, uploads, failures, storage
/status - recent download/upload jobs
/status <id> - details for a post ID or job ID
/redo <id> - rebuild queue for a feed's history (skips uploaded items)
/redo <id> --force - explicitly re-download and re-upload everything for the feed
/proxy - list saved proxies (Telegram/dashboard/MongoDB + file pool)
/addproxy <scheme://[user:pass@]host:port> [more] - save proxy/proxies (socks5/http/https)
/delproxy <proxy-url> - remove a saved proxy
/checkproxy <proxy-url> - test a proxy in the background (latest-post API + video bytes)
/restart - gracefully checkpoint and restart workers"""


class Supervisor(Protocol):
    async def restart_workers(self) -> None: ...
    def start_redo(self, feed: dict[str, Any], force: bool) -> None: ...


@dataclass
class Context:
    store: Any
    tg: Any
    supervisor: Supervisor | None
    owner_user_id: int
    large_file_backend: str = "none"
    weibo_cookie: str = ""  # forwarded to proxy checks so the test matches production auth


class CommandRouter:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self._bg: set[asyncio.Task] = set()  # background jobs (e.g. proxy checks), reported later
        self._handlers: dict[str, Callable[[dict[str, Any], list[str]], Awaitable[str]]] = {
            "start": self.cmd_start, "help": self.cmd_help, "ping": self.cmd_ping,
            "rss": self.cmd_rss, "addrss": self.cmd_addrss, "remrss": self.cmd_remrss,
            "about": self.cmd_about, "stats": self.cmd_stats, "status": self.cmd_status,
            "redo": self.cmd_redo, "restart": self.cmd_restart,
            "proxy": self.cmd_proxy, "proxies": self.cmd_proxy,
            "addproxy": self.cmd_addproxy, "delproxy": self.cmd_delproxy,
            "checkproxy": self.cmd_checkproxy,
        }

    def is_owner(self, message: dict[str, Any]) -> bool:
        sender = (message.get("from") or {}).get("id")
        return isinstance(sender, int) and sender == self.ctx.owner_user_id

    async def handle_message(self, message: dict[str, Any]) -> str | None:
        """Return the reply text for the owner, or None (non-owners get no reply and no data)."""
        text = message.get("text") or ""
        if not text.startswith("/"):
            return None
        if not self.is_owner(message):
            sender = (message.get("from") or {}).get("id")
            log.warning("denied command from non-owner user id %s", sender)
            return None
        parts = text.split()
        cmd = parts[0][1:].split("@", 1)[0].lower()
        handler = self._handlers.get(cmd)
        if handler is None:
            return "Unknown command. Send /help."
        try:
            return await handler(message, parts[1:])
        except Exception as exc:  # noqa: BLE001 - owner gets a generic error, details go to the log
            log.exception("command /%s failed", cmd)
            return f"Command failed: {type(exc).__name__}. See server logs."

    # ------------------------------------------------------------- commands
    async def cmd_start(self, _m: dict[str, Any], _a: list[str]) -> str:
        s = self.ctx.store.stats()
        return (f"Weibo → Telegram monitor v{APP_VERSION}\nFeeds: {s['feeds']}  Posts: {s['posts']}\n"
                f"Failed: {s['failed']}  Blocked: {s['blocked']}\nSend /help for commands.")

    async def cmd_help(self, _m: dict[str, Any], _a: list[str]) -> str:
        return HELP_TEXT

    async def cmd_ping(self, _m: dict[str, Any], _a: list[str]) -> str:
        return "pong"

    async def cmd_rss(self, _m: dict[str, Any], _a: list[str]) -> str:
        feeds = self.ctx.store.list_feeds()
        if not feeds:
            return "No feeds configured. Use /addrss <uid-or-url>."
        lines = []
        for f in feeds:
            line = f"#{f['feed_id']}  uid {f['uid']}  last post {f.get('last_post_id') or '-'}  checked {f.get('last_checked_at') or 'never'}"
            if f.get("last_error"):
                line += f"\n    error: {f['last_error']}"
            lines.append(line)
        return "\n".join(lines)

    async def cmd_addrss(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            return "Usage: /addrss <uid-or-url> [more]"
        if len(args) > MAX_ADD_PER_CALL:
            return f"Add at most {MAX_ADD_PER_CALL} feeds per command."
        out = []
        for raw in args:
            try:
                uid = weibo.parse_feed_input(raw)
            except weibo.FeedInputError as exc:
                out.append(f"invalid '{raw[:40]}': {exc}")
                continue
            if self.ctx.store.feeds.find_one({"uid": uid}) is None and len(self.ctx.store.list_feeds()) >= MAX_FEEDS:
                out.append(f"feed limit ({MAX_FEEDS}) reached")
                break
            feed, created = self.ctx.store.add_feed(uid, self.ctx.owner_user_id)
            out.append(f"{'added' if created else 'already exists'}: #{feed['feed_id']} uid {uid}")
        return "\n".join(out)

    async def cmd_remrss(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            return "Usage: /remrss <id> [more]"
        out = []
        for raw in args[:MAX_ADD_PER_CALL]:
            if not raw.isdigit():
                out.append(f"'{raw[:20]}' is not a numeric feed ID")
                continue
            feed = self.ctx.store.remove_feed(int(raw))
            if feed is None:
                out.append(f"no feed #{raw}")
                continue
            cancelled = self.ctx.store.cancel_pending(feed["uid"])
            out.append(f"removed #{raw} uid {feed['uid']} (cancelled {cancelled} pending jobs)")
        return "\n".join(out)

    async def cmd_about(self, _m: dict[str, Any], _a: list[str]) -> str:
        return (f"Weibo → Telegram monitor\nVersion: {APP_VERSION}\nOwner ID: {self.ctx.owner_user_id}\n"
                f"Bot API upload limit: 50 MB\nLarge-file backend: {self.ctx.large_file_backend}")

    async def cmd_stats(self, _m: dict[str, Any], _a: list[str]) -> str:
        s = self.ctx.store.stats()
        jobs = ", ".join(f"{k}={v}" for k, v in sorted(s["jobs"].items())) or "none"
        up = "\n".join(f"  {k}: {v['count']} files, {v['bytes'] / 1048576:.1f} MB" for k, v in s["uploads"].items()) or "  none"
        return (f"Feeds: {s['feeds']}\nPosts: {s['posts']}\nJobs: {jobs}\nFailed: {s['failed']}  Blocked: {s['blocked']}\n"
                f"Uploads:\n{up}")

    async def cmd_status(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            rows = self.ctx.store.recent_jobs(limit=20)
            if not rows:
                return "No jobs yet."
            return _status_overview(self.ctx.store, rows)
        if len(args) != 1:
            return "Usage: /status [id]"
        key = args[0]
        if ":" in key:
            job = self.ctx.store.get_job(key)
            if job is None:
                return "No such job."
            return _job_detail(job)
        jobs = self.ctx.store.jobs_by_post_id(key)
        if not jobs:
            return f"No jobs for post {key}."
        return "\n\n".join(_job_detail(j) for j in jobs)[:REPLY_LIMIT]

    async def cmd_redo(self, _m: dict[str, Any], args: list[str]) -> str:
        force = "--force" in args
        rest = [a for a in args if a != "--force"]
        if len(rest) != 1 or not rest[0].isdigit():
            return "Usage: /redo <feed-id> [--force]"
        feed = self.ctx.store.get_feed(int(rest[0]))
        if feed is None:
            return f"No feed #{rest[0]}."
        if self.ctx.supervisor is None:
            return "Worker supervisor unavailable."
        self.ctx.supervisor.start_redo(feed, force)
        mode = "FORCE: re-sending everything for this feed" if force else "resuming missing/failed work; uploaded items are skipped"
        return f"Redo started for feed #{feed['feed_id']} (uid {feed['uid']}). {mode}. You'll get the result in the logs."

    async def cmd_restart(self, _m: dict[str, Any], _a: list[str]) -> str:
        if self.ctx.supervisor is None:
            return "Worker supervisor unavailable."
        await self.ctx.supervisor.restart_workers()
        return "Workers restarted. In-flight uploads finished first; state was checkpointed."

    # ------------------------------------------------------------- proxies
    def _proxy_docs(self) -> list[dict[str, Any]]:
        if hasattr(self.ctx.store, "list_proxy_docs"):
            return self.ctx.store.list_proxy_docs()
        if hasattr(self.ctx.store, "list_proxies"):
            return [{"url": u, "source": "saved", "added_at": None} for u in self.ctx.store.list_proxies()]
        return []

    def _file_pool_proxies(self) -> list[str]:
        selector = getattr(self.ctx.supervisor, "selector", None)
        pool_file = getattr(selector, "pool_file", None)
        if not pool_file:
            return []
        try:
            from proxy_pool import load_pool

            return load_pool(pool_file)
        except Exception:  # noqa: BLE001 - a broken pool file is reported as empty, not a crash
            return []

    async def cmd_proxy(self, _m: dict[str, Any], _a: list[str]) -> str:
        docs = self._proxy_docs()
        lines = [f"Saved proxies (MongoDB): {len(docs)}"]
        for d in docs:
            lines.append(f"• {redact_proxy(d['url'])}  via {d.get('source') or '?'}  added {d.get('added_at') or '?'}")
        saved = {d["url"] for d in docs}
        file_pool = [u for u in self._file_pool_proxies() if u not in saved]
        if file_pool:
            lines.append(f"File pool (proxy_pool.json): {len(file_pool)} (remove by editing the file)")
            lines += [f"• {redact_proxy(u)}" for u in file_pool]
        if not docs and not file_pool:
            lines.append("No proxies saved: direct connection only. From a flagged datacenter IP "
                         "(e.g. Koyeb) Weibo may wall even the latest posts — add a clean proxy.")
        lines.append("Add: /addproxy <scheme://[user:pass@]host:port> [more]")
        lines.append("Remove: /delproxy <proxy-url>    Test: /checkproxy <proxy-url>")
        lines.append("Proxies are tried only after the direct connection fails.")
        return "\n".join(lines)[:REPLY_LIMIT]

    async def cmd_addproxy(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            return "Usage: /addproxy <scheme://[user:pass@]host:port> [more...]  (http/https/socks5)"
        if not hasattr(self.ctx.store, "add_proxy"):
            return "Proxy storage unavailable in this build."
        out = []
        added = skipped = 0
        for raw in args[:MAX_ADD_PER_CALL]:
            try:
                url = normalize_proxy(raw)
            except ProxyFormatError as exc:
                out.append(f"invalid {redact_proxy(raw)[:60]}: {exc}")
                continue
            if self.ctx.store.add_proxy(url, source="telegram"):
                added += 1
                out.append(f"added: {redact_proxy(url)}")
            else:
                skipped += 1
                out.append(f"already saved: {redact_proxy(url)}")
        out.append(f"Saved {added} new, {skipped} already present. Test one with /checkproxy <url>.")
        return "\n".join(out)[:REPLY_LIMIT]

    async def cmd_delproxy(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            return "Usage: /delproxy <proxy-url>"
        if not hasattr(self.ctx.store, "remove_proxy"):
            return "Proxy storage unavailable in this build."
        raw = args[0]
        try:
            url = normalize_proxy(raw)
        except ProxyFormatError:
            url = raw
        target = next((d["url"] for d in self._proxy_docs()
                       if d["url"] == url or redact_proxy(d["url"]) == raw), None)
        if target is not None and self.ctx.store.remove_proxy(target):
            return f"removed: {redact_proxy(target)}"
        return ("No such saved proxy. (File-pool proxies in proxy_pool.json are removed by "
                "editing that file on the server.)")

    async def cmd_checkproxy(self, message: dict[str, Any], args: list[str]) -> str:
        if not args:
            return "Usage: /checkproxy <scheme://[user:pass@]host:port>"
        try:
            url = normalize_proxy(args[0])
        except ProxyFormatError as exc:
            return f"invalid proxy: {exc}"
        chat_id = ((message.get("chat") or {}).get("id")) or ((message.get("from") or {}).get("id"))
        if self.ctx.tg is None or chat_id is None:
            return "Proxy checking is unavailable (no Telegram client in this context)."
        task = asyncio.create_task(self._run_proxy_check(url, chat_id))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return (f"Checking {redact_proxy(url)} in the background "
                f"(Weibo latest-post API + video bytes)… result will arrive here.")

    async def _run_proxy_check(self, url: str, chat_id: Any) -> None:
        cookie = (self.ctx.weibo_cookie
                  or getattr(getattr(self.ctx.supervisor, "s", None), "weibo_cookie", "") or None)
        try:
            result = await check_proxy(url, "7453780346", cookie=cookie)
            text = f"Proxy check: {result.safe_line()}"
            if result.ok and hasattr(self.ctx.store, "add_proxy"):
                if self.ctx.store.add_proxy(url, source="checkproxy"):
                    text += "\nSaved to your proxy pool."
                else:
                    text += "\n(Already in your proxy pool.)"
        except Exception as exc:  # noqa: BLE001 - report to owner, never die silently
            text = f"Proxy check failed: {type(exc).__name__}: {redact(exc, (url, cookie or ''))[:500]}"
        try:
            await self.ctx.tg.send_text(chat_id, text[:REPLY_LIMIT])
        except Exception:  # noqa: BLE001
            log.exception("failed to report proxy check result")


UNKNOWN_EMOJI = "\u2754"
STATUS_EMOJI = {"done": "\u2705", "queued": "\u23f3", "running": "\U0001f504",
              "downloaded": "\u2b07\ufe0f", "uploading": "\u2b06\ufe0f",
              "failed": "\u274c", "blocked": "\U0001f6ab"}


def _fmt_bytes(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _fmt_duration(sec: Any) -> str:
    try:
        sec = int(round(float(sec)))
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    return f"{sec // 60}:{sec % 60:02d}"


def _quality_label(j: dict[str, Any]) -> str | None:
    """[720p]-style quality tag from height/label/rendition key, e.g. for video jobs."""
    for src in (j.get("height"), j.get("label"), j.get("rendition_key"), j.get("kind", "")):
        if src:
            m = re.search(r"(\d+)p", str(src))
            if m:
                return f"[{m.group(1)}p]"
    return None


def _job_title(j: dict[str, Any]) -> str:
    kind = str(j.get("kind") or "?")
    if kind.startswith("video:"):
        q = _quality_label(j)
        return f"\U0001f3ac Video {q}" if q else "\U0001f3ac Video"
    if kind == "images":
        total = len(j.get("image_urls") or [])
        sent = int(j.get("sent_images") or 0)
        return f"\U0001f5bc Images {sent}/{total}" if total else "\U0001f5bc Images"
    if kind == "text":
        return "\U0001f4dd Text"
    if kind == "resolve":
        return "\U0001f50d Resolve video"
    return f"\U0001f4e6 {kind}"


def _short_error(error: Any) -> str:
    """Human one-liner for a stored job error (full detail stays in /status <job-id>)."""
    if not error:
        return ""
    text = str(error).splitlines()[0].strip()
    low = text.lower()
    if "bot api limit" in low or ("exceeds" in low and "limit" in low):
        return "too large (>50MB) \u2014 enable MTProto, then /redo"
    if "no audio" in low:
        return "no audio track to pair"
    if "chat not found" in low:
        return "channel not found (check TELEGRAM_CHANNEL_ID)"
    if "ok=-100" in text or "timeline unavailable" in low:
        return "Weibo login/IP wall \u2014 see /rss"
    return weibo.truncate_plain(weibo.html_to_plain_text(text), 80)


def _job_line(j: dict[str, Any]) -> str:
    status = str(j.get("status") or "?")
    parts = [f"{STATUS_EMOJI.get(status, UNKNOWN_EMOJI)} {_job_title(j)}", status]
    size = _fmt_bytes(j.get("size_bytes"))
    if size:
        parts.append(size)
    dur = _fmt_duration(j.get("duration"))
    if dur:
        parts.append(dur)
    attempts = int(j.get("attempts") or 0)
    if attempts > 1 or status in ("failed", "blocked"):
        parts.append(f"tries {attempts}")
    if status in ("failed", "blocked") and j.get("error"):
        parts.append(_short_error(j["error"]))
    if status == "done" and j.get("tg_message_id"):
        parts.append(f"msg #{j['tg_message_id']}")
    return weibo.truncate_plain(" \u00b7 ".join(parts), 120)


def _post_preview(store: Any, uid: Any, post_id: Any) -> str:
    try:
        post = store.get_post(uid, post_id) or {}
    except Exception:  # noqa: BLE001 - preview is decorative
        return ""
    text = str(post.get("text_raw") or "")
    if post.get("text_parse_mode") == "HTML":
        text = weibo.html_to_plain_text(text)
    text = " ".join(text.split())
    return weibo.truncate_plain(text, 48) if text else ""


def _status_overview(store: Any, rows: list[dict[str, Any]]) -> str:
    """Leech-bot-style status: emoji summary header, then jobs grouped by post."""
    try:
        counts = (store.stats() or {}).get("jobs") or {}
    except Exception:  # noqa: BLE001
        counts = {}
    order = ["done", "queued", "running", "downloaded", "uploading", "failed", "blocked"]
    summary = " \u00b7 ".join(f"{STATUS_EMOJI[s]} {counts.get(s, 0)} {s}" for s in order if counts.get(s, 0))
    lines = [f"\U0001f4ca Tasks \u2014 {summary}" if summary else "\U0001f4ca Latest tasks:"]
    groups: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r.get("uid"), r.get("post_id")), []).append(r)
    for (uid, post_id), jobs in groups.items():
        preview = _post_preview(store, uid, post_id)
        head = f"\U0001f4c1 Post \u2026{str(post_id)[-6:]}"
        lines.append(head + (f" \u2014 {preview}" if preview else ""))
        lines += [f"  {_job_line(j)}" for j in jobs]
    lines.append("\nDetail: /status <post-id> or /status <job-id>")
    return "\n".join(lines)[:REPLY_LIMIT]


def _job_detail(j: dict[str, Any]) -> str:
    status = str(j.get("status") or "?")
    lines = [
        f"{_job_title(j)} \u2014 {j['_id']}",
        f"status: {status} {STATUS_EMOJI.get(status, '')}".rstrip(),
    ]
    quality = _quality_label(j)
    if quality:
        lines.append(f"Quality: {quality}")
    if j.get("label"):
        lines.append(f"Format: {j['label']}")
    if str(j.get("kind") or "").startswith("video:") or j.get("size_bytes"):
        bits = []
        if j.get("size_bytes"):
            bits.append(_fmt_bytes(j["size_bytes"]))
        if _fmt_duration(j.get("duration")):
            bits.append(_fmt_duration(j["duration"]))
        if j.get("width") and j.get("height"):
            bits.append(f"{j['width']}x{j['height']}")
        if bits:
            lines.append("Media: " + " \u00b7 ".join(bits))
    if str(j.get("kind") or "") == "images":
        lines.append(f"Images sent: {int(j.get('sent_images') or 0)}/{len(j.get('image_urls') or [])}")
    if j.get("attempts"):
        lines.append(f"Attempts: {j['attempts']}")
    if j.get("error"):
        lines.append(f"Error: {_short_error(j['error'])}")
        raw = weibo.truncate_plain(str(j["error"]), 250)
        if raw != _short_error(j["error"]):
            lines.append(f"Details: {raw}")
    if j.get("tg_message_id"):
        lines.append(f"Telegram message: #{j['tg_message_id']}")
    if j.get("uploaded_at"):
        lines.append(f"Uploaded: {j['uploaded_at']}")
    if j.get("post_url"):
        lines.append(f"Source: {j['post_url']}")
    if j.get("sha256"):
        lines.append(f"SHA256: {str(j['sha256'])[:16]}\u2026")
    return "\n".join(lines)[:REPLY_LIMIT]
