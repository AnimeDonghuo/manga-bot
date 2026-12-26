"""Owner-only Telegram command router. Every command is gated by OWNER_USER_ID before any work or data access."""
from __future__ import annotations

import asyncio
import logging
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
            return "\n".join(_job_line(r) for r in rows)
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
        return "\n".join(_job_detail(j) for j in jobs)[:REPLY_LIMIT]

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


def _job_line(j: dict[str, Any]) -> str:
    return f"{j['_id']} {j['status']} attempts={j.get('attempts', 0)}"


def _job_detail(j: dict[str, Any]) -> str:
    fields = ["status", "label", "attempts", "error", "size_bytes", "duration", "width", "height", "fps",
              "codec", "sha256", "tg_message_id", "uploaded_at"]
    lines = [f"{j['_id']}"]
    for f in fields:
        if j.get(f) not in (None, "", []):
            lines.append(f"  {f}: {j[f]}")
    return "\n".join(lines)[:REPLY_LIMIT]
