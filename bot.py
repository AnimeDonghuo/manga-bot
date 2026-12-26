"""Owner-only Telegram command router. Every command is gated by OWNER_USER_ID before any work or data access."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime

_PROCESS_STARTED = time.monotonic()
from typing import Any, Awaitable, Callable, Protocol

import weibo
from translator import LANGS, translate_text
from proxy_pool import ProxyFormatError, check_proxy, normalize_proxy, redact_proxy
from redact import redact

log = logging.getLogger("bot")
APP_VERSION = "1.0.0"
MAX_FEEDS = 100
MAX_ADD_PER_CALL = 20
PROXY_ADD_LIMIT = 100  # /addproxy proxies per text message (bulk lists go by .txt file)
MAX_PROXY_LINES = 5000  # proxy lines processed from one uploaded .txt (rest reported)
MAX_PROXY_FILE_BYTES = 2 * 1024 * 1024
REPLY_LIMIT = 3800
RSS_PAGE_SIZE = 5  # feeds per /rss page, so one Telegram message stays tidy

HELP_TEXT = """Commands (owner only):
/start - welcome and quick status
/help - this help
/ping - liveness check
/rss [page] - list feeds (paged; Prev/Next buttons when there are several pages)
/addrss <uid-or-url> [more] - add Weibo feeds
/remrss <id> [more] - remove feeds by numeric ID
/about - version and owner information
/stats - feeds, posts, uploads, failures, storage
/status - recent download/upload jobs
/status <id> - details for a post ID or job ID
/redo <id> - choose what to redo: failed/blocked only, all posts, or videos only (buttons)
/redo <id> missing|all|videos - same choices as text; --force = all
/proxy - list saved proxies (Telegram/dashboard/MongoDB + file pool)
/addproxy <scheme://[user:pass@]host:port> [more] - save proxy/proxies (socks5/http/https)
/delproxy <proxy-url> - remove a saved proxy
/checkproxy <proxy-url> - test a proxy in the background (latest-post API + video bytes)
/tra - choose the post translation language (remembered; applied to new posts)
/tra <code|off> - set it directly, e.g. /tra en, /tra hi, /tra off
/restart - gracefully checkpoint and restart workers"""


class RichReply(str):
    """A reply string that may carry an inline keyboard (``markup``).

    Being a ``str`` subclass keeps every existing ``== "pong"`` / ``in`` check working;
    main.py sends ``markup`` via sendMessage when present, otherwise plain text as before.
    """

    def __new__(cls, text: str, markup: dict[str, Any] | None = None) -> "RichReply":
        obj = super().__new__(cls, text)
        obj.markup = markup
        return obj


def _status_markup() -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "status:refresh"}]]}


def _redo_markup(feed_id: Any) -> dict[str, Any]:
    return {"inline_keyboard": [
        [{"text": "🔁 Failed/blocked only", "callback_data": f"redo:{feed_id}:missing"}],
        [{"text": "📤 All latest posts", "callback_data": f"redo:{feed_id}:all"}],
        [{"text": "🎬 Videos only", "callback_data": f"redo:{feed_id}:videos"}],
    ]}


REDO_SCOPES = ("missing", "all", "videos")

ACTIVE_JOB_STATUSES = ("queued", "running", "downloaded", "uploading", "failed", "blocked")


def _tra_markup(current: str) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    codes = sorted(LANGS)
    for i in range(0, len(codes), 2):
        row = []
        for code in codes[i:i + 2]:
            label = ("✅ " if code == current else "") + LANGS[code]
            row.append({"text": label, "callback_data": f"tra:{code}"})
        rows.append(row)
    rows.append([{"text": ("✅ " if not current else "") + "🚫 Off (original language)",
                  "callback_data": "tra:off"}])
    return {"inline_keyboard": rows}


def _rss_markup(page: int, total_pages: int) -> dict[str, Any] | None:
    """Prev / page-count / Next inline buttons for one /rss page (1-based pages)."""
    if total_pages <= 1:
        return None
    row: list[dict[str, str]] = []
    if page > 1:
        row.append({"text": "‹ Prev", "callback_data": f"rss:{page - 1}"})
    row.append({"text": f"{page} / {total_pages}", "callback_data": f"rss:{page}"})
    if page < total_pages:
        row.append({"text": "Next ›", "callback_data": f"rss:{page + 1}"})
    return {"inline_keyboard": [row]}


def _fmt_checked(value: Any) -> str:
    """Human-friendly checked-at label ('26 Dec 2026, 09:12') — no raw microseconds."""
    if value in (None, ""):
        return "never"
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y, %H:%M")
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%d %b %Y, %H:%M")
    except ValueError:
        return text.split(".")[0].replace("T", " ")[:16]


class Supervisor(Protocol):
    async def restart_workers(self) -> None: ...
    def start_redo(self, feed: dict[str, Any], force: bool = False, scope: str = "missing") -> None: ...


@dataclass
class Context:
    store: Any
    tg: Any
    supervisor: Supervisor | None
    owner_user_id: int
    large_file_backend: str = "none"
    mtproto_ready: bool = False  # TELEGRAM_API_ID/HASH present (for precise /about diagnostics)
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
            "tra": self.cmd_tra, "translate": self.cmd_tra,
            "proxy": self.cmd_proxy, "proxies": self.cmd_proxy,
            "addproxy": self.cmd_addproxy, "delproxy": self.cmd_delproxy,
            "checkproxy": self.cmd_checkproxy,
        }

    def is_owner(self, message: dict[str, Any]) -> bool:
        sender = (message.get("from") or {}).get("id")
        return isinstance(sender, int) and sender == self.ctx.owner_user_id

    async def handle_message(self, message: dict[str, Any]) -> str | None:
        """Return the reply text for the owner, or None (non-owners get no reply and no data)."""
        document = message.get("document")
        if document:
            if not self.is_owner(message):
                log.warning("denied document upload from non-owner user id %s",
                            (message.get("from") or {}).get("id"))
                return None
            return await self._handle_proxy_document(message)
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

    async def cmd_rss(self, _m: dict[str, Any], args: list[str]) -> RichReply | str:
        feeds = self.ctx.store.list_feeds()
        if not feeds:
            return "No feeds configured. Use /addrss <uid-or-url>."
        page = 1
        if args:
            try:
                page = int(args[0])
            except ValueError:
                return "Usage: /rss [page]"
        return await self._render_rss(feeds, page)

    async def _render_rss(self, feeds: list[dict[str, Any]], page: int = 1) -> RichReply | str:
        """One tidy page of feeds (RSS_PAGE_SIZE per message) with Prev/Next buttons."""
        total = len(feeds)
        total_pages = (total + RSS_PAGE_SIZE - 1) // RSS_PAGE_SIZE
        page = max(1, min(page, total_pages))
        start = (page - 1) * RSS_PAGE_SIZE
        chunk = feeds[start:start + RSS_PAGE_SIZE]
        try:
            lang = self.ctx.store.get_setting("translate_to", "")
        except Exception:  # noqa: BLE001
            lang = ""
        lines = [f"📡 RSS feeds ({total})",
                 f"Page {page} of {total_pages} · showing {start + 1}-{start + len(chunk)}"]
        blocks = []
        for f in chunk:
            name = str(f.get("screen_name") or "")
            if name and lang:
                try:
                    name, _route = await self._translate_via_routes(name, lang, timeout=12)
                except Exception:  # noqa: BLE001 - fall back to the original name
                    pass
            title = f"#{f['feed_id']}  {name} ({f['uid']})" if name else f"#{f['feed_id']}  UID {f['uid']}"
            block = [title,
                     f"    last post: {f.get('last_post_id') or '-'} · checked: {_fmt_checked(f.get('last_checked_at'))}"]
            if f.get("last_error"):
                block.append(f"    ⚠️ error: {str(f['last_error'])[:160]}")
            blocks.append("\n".join(block))
        text = "\n".join(lines) + "\n\n" + "\n\n".join(blocks)
        markup = _rss_markup(page, total_pages)
        return RichReply(text, markup=markup) if markup else text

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

    async def handle_callback_query(self, query: dict[str, Any]) -> None:
        """Inline-button presses: /status Refresh and /redo scope choices. Owner-only.

        Edits the original message in place (the status message stays in chat with its
        buttons) and answers the callback with a toast. Never raises.
        """
        tg = self.ctx.tg
        qid = query.get("id")
        data = str(query.get("data") or "")
        sender = (query.get("from") or {}).get("id")
        if not (isinstance(sender, int) and sender == self.ctx.owner_user_id):
            log.warning("denied callback from non-owner user id %s", sender)
            if tg is not None and qid:
                try:
                    await tg.answer_callback_query(qid, "Not authorized")
                except Exception:  # noqa: BLE001
                    pass
            return
        message = query.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        toast = "Done"
        try:
            if data == "status:refresh":
                try:
                    rows = self.ctx.store.recent_jobs(limit=20, statuses=ACTIVE_JOB_STATUSES)
                except TypeError:
                    rows = [r for r in self.ctx.store.recent_jobs(limit=50)
                            if r.get("status") in ACTIVE_JOB_STATUSES]
                text = (_status_overview(self.ctx.store, rows)
                        if self.ctx.store.job_status_counts() else "No jobs yet.")
                if tg is not None and chat_id is not None and message_id is not None:
                    await tg.edit_message_text(chat_id, int(message_id), text,
                                               reply_markup=_status_markup())
                toast = "Updated ✅"
            elif data.startswith("rss:"):
                try:
                    page = int(data[4:])
                except ValueError:
                    raise ValueError("bad rss page")
                feeds = self.ctx.store.list_feeds()
                rendered = await self._render_rss(feeds, page)
                markup = getattr(rendered, "markup", None)
                if tg is not None and chat_id is not None and message_id is not None:
                    await tg.edit_message_text(chat_id, int(message_id), str(rendered),
                                               reply_markup=markup if markup is not None else {"inline_keyboard": []})
                toast = "📡 Feeds"
            elif data.startswith("tra:"):
                code = data[4:]
                if code == "off":
                    self.ctx.store.set_setting("translate_to", "")
                    text = "🌐 Translation OFF - posts will be sent in the original language."
                    toast = "Translation off"
                elif code in LANGS:
                    self.ctx.store.set_setting("translate_to", code)
                    text = (f"🌐 Translation language set to {LANGS[code]} - new posts will be "
                            "translated (text posts + video captions). Use /tra to change.")
                    text += await self._tra_probe(code)
                    toast = f"🌐 {LANGS[code]}"
                else:
                    raise ValueError("bad language")
                if tg is not None and chat_id is not None and message_id is not None:
                    await tg.edit_message_text(chat_id, int(message_id), text)
            elif data.startswith("redo:"):
                parts = data.split(":")
                if len(parts) != 3 or parts[2] not in REDO_SCOPES:
                    raise ValueError("bad redo scope")
                feed = self.ctx.store.get_feed(int(parts[1]))
                if feed is None:
                    raise ValueError("no such feed")
                if self.ctx.supervisor is None:
                    raise ValueError("worker supervisor unavailable")
                self.ctx.supervisor.start_redo(feed, scope=parts[2])
                text = _redo_started_text(feed, parts[2])
                if tg is not None and chat_id is not None and message_id is not None:
                    await tg.edit_message_text(chat_id, int(message_id), text)
                toast = "Redo started 🔁"
            else:
                toast = "Unknown button"
        except Exception as exc:  # noqa: BLE001 - e.g. Telegram "message is not modified"
            log.warning("callback %r failed: %s", data[:40], type(exc).__name__)
            toast = "Already up to date" if "not modified" in str(exc).lower() else "Something went wrong"
        finally:
            if tg is not None and qid:
                try:
                    await tg.answer_callback_query(qid, toast)
                except Exception:  # noqa: BLE001
                    pass

    async def cmd_about(self, _m: dict[str, Any], _a: list[str]) -> str:
        if self.ctx.large_file_backend == "mtproto":
            large = "MTProto ON (bot session; files over 50 MB go to your DM, not the channel)"
        elif getattr(self.ctx, "mtproto_ready", False):
            large = ("MTProto OFF - but TELEGRAM_API_ID/HASH are set! Just add "
                     "LARGE_FILE_BACKEND=mtproto on the server, redeploy, then /redo")
        else:
            large = ("MTProto OFF - set LARGE_FILE_BACKEND=mtproto + TELEGRAM_API_ID/HASH "
                     "on the server (my.telegram.org/apps), then redeploy + /redo")
        lang = ""
        last_err = ""
        try:
            lang = self.ctx.store.get_setting("translate_to", "")
            last_err = self.ctx.store.get_setting("translate_last_error", "")
        except Exception:  # noqa: BLE001
            pass
        tra = f"Translation: {LANGS[lang]}" if lang in LANGS else "Translation: OFF"
        if lang:
            tra += f" (last error: {last_err})" if last_err else " (no recent errors)"
        return (f"Weibo → Telegram monitor\nVersion: {APP_VERSION}\nOwner ID: {self.ctx.owner_user_id}\n"
                f"Bot API upload limit: 50 MB\nLarge files (>50 MB): {large}\n{tra}")

    async def cmd_stats(self, _m: dict[str, Any], _a: list[str]) -> str:
        s = self.ctx.store.stats()
        jobs = ", ".join(f"{k}={v}" for k, v in sorted(s["jobs"].items())) or "none"
        up = "\n".join(f"  {k}: {v['count']} files, {v['bytes'] / 1048576:.1f} MB" for k, v in s["uploads"].items()) or "  none"
        return (f"Feeds: {s['feeds']}\nPosts: {s['posts']}\nJobs: {jobs}\nFailed: {s['failed']}  Blocked: {s['blocked']}\n"
                f"Uploads:\n{up}")

    async def cmd_status(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            # Overview shows ACTIVE work only (no completed jobs cluttering it);
            # totals in the header still count everything. Details stay available
            # via /status <post-id> / <job-id>.
            try:
                rows = self.ctx.store.recent_jobs(limit=20, statuses=ACTIVE_JOB_STATUSES)
            except TypeError:  # older store without the statuses filter
                rows = [r for r in self.ctx.store.recent_jobs(limit=50)
                        if r.get("status") in ACTIVE_JOB_STATUSES]
            if not self.ctx.store.job_status_counts():
                return "No jobs yet."
            return RichReply(_status_overview(self.ctx.store, rows), markup=_status_markup())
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

    def _proxy_candidates(self, limit: int = 4) -> list[str | None]:
        """Direct first, then saved proxies (supervisor selector, else the store).

        Translation rate limits are per egress IP, so if Koyeb's direct IP is
        limited a saved proxy with a different IP can still translate.
        """
        candidates: list[Any] = []
        selector = getattr(self.ctx.supervisor, "selector", None)
        if selector is not None and hasattr(selector, "candidates"):
            try:
                candidates = list(selector.candidates() or [])
            except Exception:  # noqa: BLE001 - fall back to store/direct below
                candidates = []
        if not any(c is not None for c in candidates):
            try:
                candidates += list(self.ctx.store.list_proxies() or [])
            except Exception:  # noqa: BLE001
                pass
        ordered: list[str | None] = []
        seen: set[str | None] = set()
        for proxy in [None, *[c for c in candidates if c]]:
            if proxy not in seen:
                seen.add(proxy)
                ordered.append(proxy)
        return ordered[:limit]

    async def _translate_via_routes(self, text: str, target: str, *, timeout: float = 12) -> tuple[str, str | None]:
        """Translate via direct, then saved proxies; return (text, route_used)."""
        last: Exception | None = None
        for proxy in self._proxy_candidates():
            try:
                return await translate_text(text, target, proxy=proxy, timeout=timeout), proxy
            except Exception as exc:  # noqa: BLE001 - try the next route
                last = exc
                log.debug("bot translation via %s failed (%s)", "direct" if proxy is None else redact_proxy(proxy),
                          type(exc).__name__)
        raise (last if last is not None else RuntimeError("translation failed"))

    async def _tra_probe(self, code: str) -> str:
        """Live translation check appended to /tra replies, so the owner sees
        immediately whether the endpoints are reachable from this server (direct
        or via a saved proxy, which can bypass per-IP rate limits)."""
        sample = "你好，世界！这是一个测试。"
        try:
            out, proxy = await self._translate_via_routes(sample, code, timeout=12)
        except Exception as exc:  # noqa: BLE001 - report, never fail the command
            return (f"\n⚠️ Live test FAILED ({type(exc).__name__}) - translation is unreachable "
                    "from this server right now (direct and any saved proxies tried), so new posts "
                    "will fall back to the original language until it responds again. Add a proxy "
                    "with /addproxy or in Dashboard → Proxies — a different IP often bypasses the "
                    "rate limit. /about shows the last error.")
        route = "direct" if proxy is None else f"proxy {redact_proxy(proxy)}"
        return f"\n✅ Live test works via {route}: {sample} → {out}"

    async def cmd_tra(self, _m: dict[str, Any], args: list[str]) -> RichReply | str:
        """Choose the post translation language (persisted; applied to new posts).

        Bare /tra shows language buttons; /tra <code|name|off> sets it directly.
        """
        store = self.ctx.store
        if args:
            a = args[0].lower()
            if a in ("off", "none", "original"):
                store.set_setting("translate_to", "")
                return "🌐 Translation OFF - posts will be sent in the original language."
            code = a if a in LANGS else next((k for k, v in LANGS.items() if v.lower() == a), None)
            if code:
                store.set_setting("translate_to", code)
                return (f"🌐 Translation language set to {LANGS[code]} - new posts will be translated."
                        + await self._tra_probe(code))
            return "Usage: /tra [en|hi|es|fr|de|it|pt|ru|ja|ko|off] - or just /tra to pick with buttons."
        current = store.get_setting("translate_to", "") if hasattr(store, "get_setting") else ""
        cur_name = LANGS.get(current, "Off (original language)")
        text = (f"🌐 Translate new posts to: {cur_name}\n"
                "Pick a language - it will be remembered and applied to every new post "
                "(text posts + video captions). If translation is unreachable, the original is sent.")
        try:
            last_err = store.get_setting("translate_last_error", "")
        except Exception:  # noqa: BLE001
            last_err = ""
        if last_err:
            text += f"\n⚠️ Last translation error: {last_err}"
        return RichReply(text, markup=_tra_markup(current))

    async def cmd_redo(self, _m: dict[str, Any], args: list[str]) -> RichReply | str:
        force = "--force" in args
        rest = [a for a in args if a != "--force"]
        scope = None
        if rest and rest[-1] in REDO_SCOPES:
            scope = rest.pop()
        if len(rest) != 1 or not rest[0].isdigit():
            return "Usage: /redo <feed-id> [missing|all|videos] [--force]"
        feed = self.ctx.store.get_feed(int(rest[0]))
        if feed is None:
            return f"No feed #{rest[0]}."
        if self.ctx.supervisor is None:
            return "Worker supervisor unavailable."
        if scope is None:
            scope = "all" if force else None
        if scope is None:
            # Ask first: buttons (🔁 failed only / 📤 all / 🎬 videos only), text fallback below.
            prompt = (
                f"Redo feed #{feed['feed_id']} (uid {feed['uid']}) — what should I redo?\n"
                "🔁 Failed/blocked/missing only (uploaded items are skipped)\n"
                "📤 All latest posts (re-sends everything; duplicates expected)\n"
                "🎬 Videos only (re-upload videos; text/images untouched)\n"
                "Tap a button, or use /redo <id> missing|all|videos.")
            return RichReply(prompt, markup=_redo_markup(feed["feed_id"]))
        self.ctx.supervisor.start_redo(feed, scope=scope)
        return _redo_started_text(feed, scope)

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

    def _proxy_lines(self, lines: list[str], *, source: str, label: str) -> str:
        """Validate + save proxy lines from an uploaded .txt; return the summary reply."""
        if not hasattr(self.ctx.store, "add_proxy"):
            return "Proxy storage unavailable in this build."
        valid: list[str] = []
        invalid: list[str] = []
        received = 0
        truncated = 0
        for line in lines:
            s = str(line).strip()
            if not s or s.startswith("#"):
                continue
            received += 1
            if received > MAX_PROXY_LINES:
                truncated += 1
                continue
            try:
                valid.append(normalize_proxy(s))
            except ProxyFormatError as exc:
                invalid.append(f"{redact_proxy(s)[:60]}: {exc}")
        if hasattr(self.ctx.store, "add_proxies"):
            added, skipped = self.ctx.store.add_proxies(valid, source=source)
        else:
            added = sum(1 for u in valid if self.ctx.store.add_proxy(u, source=source))
            skipped = len(valid) - added
        out = [f"📄 {label}: {received} proxy lines",
               f"✅ Saved {added} new · {skipped} already present · ❌ invalid {len(invalid)}"]
        if truncated:
            out.append(f"⚠️ Only the first {MAX_PROXY_LINES} lines were processed; {truncated} more ignored — split the file and send the rest separately.")
        for item in invalid[:10]:
            out.append(f"invalid {item}")
        if len(invalid) > 10:
            out.append(f"…and {len(invalid) - 10} more invalid lines")
        out.append("Format-checked and saved. Live-test one with /checkproxy <url>.")
        return "\n".join(out)[:REPLY_LIMIT]

    async def _handle_proxy_document(self, message: dict[str, Any]) -> str:
        """Owner sent a .txt file: download it and save every proxy line in bulk."""
        doc = message.get("document") or {}
        name = str(doc.get("file_name") or "proxies.txt")
        mime = str(doc.get("mime_type") or "")
        if not (name.lower().endswith(".txt") or mime.startswith("text/")):
            return "Please send a .txt proxy list (one proxy URL per line)."
        try:
            size = int(doc.get("file_size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size > MAX_PROXY_FILE_BYTES:
            return f"File too large ({size} bytes; max {MAX_PROXY_FILE_BYTES}). Split it into smaller .txt files."
        tg = self.ctx.tg
        if tg is None or not hasattr(tg, "download_file"):
            return "File download is unavailable in this build."
        try:
            blob = await tg.download_file(str(doc.get("file_id") or ""))
        except Exception as exc:  # noqa: BLE001 - tell the owner, never raise into the loop
            return f"Could not download {name}: {type(exc).__name__} (see server logs)."
        return self._proxy_lines(blob.decode("utf-8", "replace").splitlines(),
                                 source="telegram-file", label=name)

    async def cmd_addproxy(self, _m: dict[str, Any], args: list[str]) -> str:
        if not args:
            return "Usage: /addproxy <scheme://[user:pass@]host:port> [more...]  (http/https/socks5)"
        if not hasattr(self.ctx.store, "add_proxy"):
            return "Proxy storage unavailable in this build."
        out = []
        added = skipped = 0
        for raw in args[:PROXY_ADD_LIMIT]:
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
        if len(args) > PROXY_ADD_LIMIT:
            out.append(f"⚠️ Only the first {PROXY_ADD_LIMIT} proxies in this message were saved; {len(args) - PROXY_ADD_LIMIT} ignored. Send a .txt file for bulk lists.")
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
    if "large_file_backend is not mtproto" in low:
        return "too large (>50MB) \u2014 MTProto OFF (see /about), then /redo"
    if "peer_id_invalid" in low:
        return "MTProto could not resolve the upload destination (peer_id_invalid) - send the bot /start in DM once, then /redo"
    if "mtproto upload failed" in low or "mtproto upload returned" in low:
        return "MTProto upload failed \u2014 check server logs (TELEGRAM_API_ID/HASH?)"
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


def _redo_started_text(feed: dict[str, Any], scope: str) -> str:
    mode = {"missing": "resuming missing/failed work; uploaded items are skipped",
            "all": "FORCE: re-sending everything for this feed",
            "videos": "re-uploading videos only; text/images untouched"}.get(scope, scope)
    return (f"Redo started for feed #{feed['feed_id']} (uid {feed['uid']}). {mode}. "
            "You'll get the result in the logs.")


def _fmt_elapsed(seconds: float) -> str:
    """Leech-style elapsed: 45s / 11m39s / 2h05m / 1d3h."""
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def _job_elapsed(j: dict[str, Any]) -> str:
    import datetime as _dt
    end = j.get("uploaded_at") or j.get("updated_at") or j.get("created_at")
    start = j.get("created_at") or j.get("updated_at")
    if not isinstance(end, _dt.datetime) or not isinstance(start, _dt.datetime):
        return ""
    delta = (end - start).total_seconds()
    if j.get("status") not in ("done", "failed", "blocked"):
        delta = (_dt.datetime.now(end.tzinfo) - start).total_seconds()
    return _fmt_elapsed(delta) if delta >= 0 else ""


def _progress_line(j: dict[str, Any]) -> str:
    """Leech-bot style bar: [●●●●●○○○○○] 42% (real % where known, else by status)."""
    status = str(j.get("status") or "?")
    pct: float | None = None
    if status == "done":
        pct = 1.0
    elif str(j.get("kind") or "") == "images":
        total = len(j.get("image_urls") or [])
        if total:
            pct = min(1.0, int(j.get("sent_images") or 0) / total)
    elif str(j.get("kind") or "") == "text":
        total = int(j.get("total_chunks") or 0)
        if total:
            pct = min(1.0, int(j.get("sent_chunks") or 0) / total)
    label_words = {"queued": "Queued", "running": "Working", "downloaded": "Downloaded",
                   "uploading": "Upload", "failed": "Failed", "blocked": "Blocked", "done": "Done"}
    if pct is None:
        filled = 5 if status in ("running", "downloaded", "uploading") else 0
        bar = "●" * filled + "○" * (10 - filled)
        return f"[{bar}] {label_words.get(status, status)}"
    filled = int(round(pct * 10))
    bar = "●" * filled + "○" * (10 - filled)
    return f"[{bar}] {pct * 100:.0f}%"


def _bot_stats_line() -> str:
    """BOT STATS footer like leech bots: CPU/RAM/FREE/UP (stdlib only, best-effort)."""
    fields: list[str] = []
    try:
        with open("/proc/loadavg", encoding="utf-8") as fh:
            load1 = float(fh.read().split()[0])
        fields.append(f"CPU: {load1 / (os.cpu_count() or 1) * 100:.1f}%")
    except Exception:  # noqa: BLE001
        pass
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total, avail = info.get("MemTotal"), info.get("MemAvailable")
        if total and avail is not None:
            fields.append(f"RAM: {(total - avail) / total * 100:.1f}%")
    except Exception:  # noqa: BLE001
        pass
    try:
        free = shutil.disk_usage(".").free
        fields.append(f"FREE: {_fmt_bytes(free)}")
    except Exception:  # noqa: BLE001
        pass
    fields.append(f"UP: {_fmt_elapsed(time.monotonic() - _PROCESS_STARTED)}")
    return " · ".join(fields)


def _status_overview(store: Any, rows: list[dict[str, Any]]) -> str:
    """Leech-bot-style status (POC): numbered tasks with progress bars + BOT STATS footer.

    Active work first, then queued, problems, and recent finishes. The message carries a
    persistent 🔄 Refresh button (see _status_markup) that edits this same message.
    """
    try:
        counts = (store.stats() or {}).get("jobs") or {}
    except Exception:  # noqa: BLE001
        counts = {}
    order = ["done", "queued", "running", "downloaded", "uploading", "failed", "blocked"]
    summary = " \u00b7 ".join(f"{STATUS_EMOJI[s]} {counts.get(s, 0)} {s}" for s in order if counts.get(s, 0))
    lines = [f"\U0001f4ca Tasks \u2014 {summary}" if summary else "\U0001f4ca Latest tasks:"]
    if not rows:
        lines.append("\u2705 No active tasks \u2014 everything is completed.")
        lines.append("\nDetail: /status <post-id> or /status <job-id> \u00b7 press \U0001f504 Refresh to update here")
        return "\n".join(lines)[:REPLY_LIMIT]
    priority = {"running": 0, "uploading": 0, "downloaded": 0, "queued": 1,
                "blocked": 2, "failed": 2, "done": 3}
    ordered = sorted(rows, key=lambda r: priority.get(str(r.get("status") or ""), 4))
    preview_cache: dict[tuple[Any, Any], str] = {}
    shown = 0
    for j in ordered:
        if shown >= 8:
            lines.append(f"\u2026 +{len(ordered) - shown} more (use /status <post-id> for detail)")
            break
        shown += 1
        key = (j.get("uid"), j.get("post_id"))
        if key not in preview_cache:
            preview_cache[key] = _post_preview(store, j.get("uid"), j.get("post_id"))
        title = preview_cache[key] or f"Post \u2026{str(j.get('post_id'))[-6:]}"
        lines.append(f"{shown}. {title}")
        lines.append(f"   {_progress_line(j)}")
        lines.append(f"   {_job_line(j)}")
        elapsed = _job_elapsed(j)
        if elapsed:
            lines.append(f"   Past: {elapsed}")
    stats = _bot_stats_line()
    if stats:
        lines.append("\u2570\u2500 BOT STATS")
        lines.append(f"   {stats}")
    lines.append("\nDetail: /status <post-id> or /status <job-id> \u00b7 press \U0001f504 Refresh to update here")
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
