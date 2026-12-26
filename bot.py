"""Owner-only Telegram command router. Every command is gated by OWNER_USER_ID before any work or data access."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol

import weibo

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


class CommandRouter:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self._handlers: dict[str, Callable[[dict[str, Any], list[str]], Awaitable[str]]] = {
            "start": self.cmd_start, "help": self.cmd_help, "ping": self.cmd_ping,
            "rss": self.cmd_rss, "addrss": self.cmd_addrss, "remrss": self.cmd_remrss,
            "about": self.cmd_about, "stats": self.cmd_stats, "status": self.cmd_status,
            "redo": self.cmd_redo, "restart": self.cmd_restart,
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
