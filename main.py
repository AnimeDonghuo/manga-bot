"""Application entrypoint: web server + Telegram command loop + feed poller + download/upload workers.

Run: python main.py   (binds 0.0.0.0:$PORT). SIGTERM triggers a graceful drain and checkpoint.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
import uuid
from typing import Any

from aiohttp import web
from pymongo import MongoClient

from bot import CommandRouter, Context
from config import ConfigError, Settings
from proxy_pool import ProxySelector
from redact import redact
from store import Store
from telegram_api import TelegramClient
from web import build_app
from weibo import split_text_exact
from mtproto_uploader import MtprotoUploader
from worker import BotApiUploader, Deps, GridFSBlobStore, RoutingUploader, Worker

log = logging.getLogger("main")
DRAIN_TIMEOUT = 600


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: tuple[str, ...]):
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage(), self.secrets)
        record.args = ()
        return True


class App:
    def __init__(self, settings: Settings):
        self.s = settings
        self.stop_event = asyncio.Event()
        self.client = MongoClient(settings.mongo_uri, serverSelectionTimeoutMS=10000)
        self.db = self.client[settings.mongo_db]
        self.store = Store(self.db)
        self.blobs = GridFSBlobStore(self.db)
        # File pool (verified proxies) + MongoDB proxies saved via Telegram/dashboard.
        self.selector = ProxySelector(settings.proxy_pool_file, extra=self.store.list_proxies)
        self.tasks: list[asyncio.Task] = []
        self.worker: Worker | None = None
        self.worker_ids: list[str] = []
        self.tg: TelegramClient | None = None
        self.router: CommandRouter | None = None
        self.redo_tasks: set[asyncio.Task] = set()
        self._restart_lock = asyncio.Lock()

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        self.store.ensure_indexes()
        recovered = self.store.recover_stale()
        log.info("startup: recovered %d interrupted jobs", recovered)
        if getattr(self.s, "weibo_cookie", ""):
            log.info("weibo timeline auth: WEIBO_COOKIE configured")
        else:
            log.info("weibo timeline auth: no WEIBO_COOKIE set (guest-only; timeline listing will "
                     "likely fail with ok=-100 - see README 'Weibo login cookie')")
        self.tg = TelegramClient(self.s.bot_token)
        await self.tg.__aenter__()
        bot_api = BotApiUploader(self.tg)
        if self.s.large_file_backend == "mtproto":
            self._mtproto = MtprotoUploader(self.s.api_id, self.s.api_hash, self.s.bot_token,
                                            workdir=self.s.download_dir, store=self.store)
            # Large (>50 MB) videos go to the owner's DM, not the channel.
            self._uploader = RoutingUploader(bot_api, self._mtproto,
                                             large_file_chat_id=str(self.s.owner_user_id))
            log.info("mtproto: enabled (LARGE_FILE_BACKEND=mtproto, bot-token session); "
                     "files over 50 MB will go via MTProto")
            self.tasks.append(asyncio.create_task(self._probe_mtproto(), name="mtproto-probe"))
        else:
            self._mtproto = None
            self._uploader = bot_api  # files over 50 MB are then recorded as blocked
            if self.s.api_id and self.s.api_hash:
                log.warning("mtproto: TELEGRAM_API_ID/HASH are set but LARGE_FILE_BACKEND=%s - "
                            "MTProto is still OFF. Set LARGE_FILE_BACKEND=mtproto and redeploy "
                            "to enable it; until then files over 50 MB are blocked.",
                            self.s.large_file_backend)
            else:
                log.info("mtproto: disabled (LARGE_FILE_BACKEND=%s) - files over 50 MB will be "
                         "blocked. To enable: set LARGE_FILE_BACKEND=mtproto and "
                         "TELEGRAM_API_ID + TELEGRAM_API_HASH (create an app at "
                         "my.telegram.org/apps), then redeploy.",
                         self.s.large_file_backend)
        self.router = CommandRouter(Context(store=self.store, tg=self.tg, supervisor=self, owner_user_id=self.s.owner_user_id,
                                            large_file_backend=self.s.large_file_backend,
                                            mtproto_ready=bool(self.s.api_id and self.s.api_hash),
                                            weibo_cookie=getattr(self.s, "weibo_cookie", "") or ""))
        self._start_worker_generation()
        self.tasks.append(asyncio.create_task(self._telegram_loop(), name="telegram"))
        self.tasks.append(asyncio.create_task(self._poll_loop(), name="poller"))

    async def _probe_mtproto(self) -> None:
        """Verify the MTProto bot session at startup so config problems show in the logs
        immediately instead of as failed uploads later. Non-fatal either way."""
        try:
            username = await asyncio.wait_for(self._mtproto.probe(), timeout=90)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error("mtproto: session FAILED to start: %s - uploads over 50 MB will fail "
                      "until TELEGRAM_API_ID/TELEGRAM_API_HASH are valid",
                      redact(exc, self.s.secrets))
            return
        log.info("mtproto: session OK - bot logged in via MTProto%s",
                 f" as @{username}" if username else "")

    def _new_worker(self) -> Worker:
        wid = f"w-{uuid.uuid4().hex[:12]}"
        deps = Deps(store=self.store, blobs=self.blobs, tg=self.tg, uploader=self._uploader, selector=self.selector,
                    channel_id=self.s.channel_id, ffmpeg=self.s.ffmpeg, ffprobe=self.s.ffprobe,
                    download_dir=self.s.download_dir, poll_interval=self.s.poll_interval,
                    weibo_cookie=getattr(self.s, "weibo_cookie", "") or "")
        return Worker(deps, wid)

    def _start_worker_generation(self) -> None:
        self.worker = self._new_worker()
        self.worker_ids.append(self.worker.worker_id)
        self.tasks.append(asyncio.create_task(self._worker_loop(self.worker), name="worker"))

    async def _worker_loop(self, w: Worker) -> None:
        while not self.stop_event.is_set() and not w.draining:
            self.store.heartbeat(w.worker_id)
            try:
                worked = await w.run_once()
            except Exception as exc:  # noqa: BLE001
                log.error("worker loop error: %s", redact(exc, self.s.secrets))
                worked = False
            if not worked:
                await asyncio.sleep(2)

    async def _poll_loop(self) -> None:
        first = True
        while not self.stop_event.is_set():
            if self.worker and not self.worker.draining:
                self.store.heartbeat("poller")
                try:
                    summary = await self.worker.poll_once()
                    log.info("poll: %s", summary)
                except Exception as exc:  # noqa: BLE001
                    log.error("poll error: %s", redact(exc, self.s.secrets))
            wait = 30 if first else self.s.poll_interval
            first = False
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def _telegram_loop(self) -> None:
        assert self.tg and self.router
        backoff = 1
        conflicts = 0
        while not self.stop_event.is_set():
            try:
                updates = await self.tg.get_updates(self.store.get_offset())
                backoff = 1
                conflicts = 0
                for upd in updates:
                    msg = upd.get("message")
                    if msg:
                        reply = await self.router.handle_message(msg)
                        if reply:
                            markup = getattr(reply, "markup", None)
                            if markup:
                                # Inline-button replies (status/redo prompts) go as one
                                # message with the keyboard attached; it stays in chat.
                                await self.tg.send_message(msg["chat"]["id"], str(reply),
                                                           reply_markup=markup)
                            else:
                                for chunk in split_text_exact(reply, 4000):
                                    await self.tg.send_text(msg["chat"]["id"], chunk)
                    query = upd.get("callback_query")
                    if query:
                        await self.router.handle_callback_query(query)
                    self.store.set_offset(int(upd["update_id"]) + 1)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "code", None) == 409:
                    # Another instance is long-polling this bot (e.g. the previous deploy still running,
                    # a second service, or a local `python main.py`), or a webhook is set for this token.
                    # Only one getUpdates consumer may exist per token; code cannot stop the other
                    # instance, so back off (never hammer, never crash-loop) and say so loudly.
                    conflicts += 1
                    log.warning("getUpdates conflict #%d: another poller/webhook is using this bot token; "
                                "waiting 30s (%s)", conflicts, redact(exc, self.s.secrets))
                    if conflicts >= 3:
                        log.error("getUpdates still conflicting after %d tries: bot commands will not arrive "
                                  "until the duplicate instance is stopped (old deploy/local run) or the "
                                  "webhook is removed - only ONE instance may poll this token", conflicts)
                    await asyncio.sleep(30)
                    continue
                log.error("telegram poll error: %s", redact(exc, self.s.secrets))
                await asyncio.sleep(min(60, backoff))
                backoff *= 2

    # ------------------------------------------------------------- supervisor API
    def start_redo(self, feed: dict[str, Any], force: bool = False, scope: str = "missing") -> None:
        async def run() -> None:
            assert self.worker is not None
            try:
                result = await self.worker.redo_feed(feed, force=force, scope=scope)
                log.info("redo feed %s done: %s", feed["feed_id"], result)
            except Exception as exc:  # noqa: BLE001
                log.error("redo feed %s failed: %s", feed["feed_id"], redact(exc, self.s.secrets))
        task = asyncio.create_task(run(), name=f"redo-{feed['feed_id']}")
        self.redo_tasks.add(task)
        task.add_done_callback(self.redo_tasks.discard)

    async def restart_workers(self) -> None:
        """Graceful restart: drain in-flight job, checkpoint, release leases, start a fresh worker."""
        async with self._restart_lock:
            await self._drain_and_checkpoint()
            self._start_worker_generation()
            log.info("workers restarted")

    async def _drain_and_checkpoint(self) -> None:
        w = self.worker
        if w is None:
            return
        w.draining = True
        waited = 0
        while w.busy and waited < DRAIN_TIMEOUT:
            await asyncio.sleep(1)
            waited += 1
        released = self.store.release_owner(w.worker_id)
        log.info("checkpoint: released %d jobs from %s", released, w.worker_id)

    async def shutdown(self) -> None:
        self.stop_event.set()
        await self._drain_and_checkpoint()
        for t in self.tasks + list(self.redo_tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, *self.redo_tasks, return_exceptions=True)
        if getattr(self, "_mtproto", None):
            await self._mtproto.stop()
        if self.tg:
            await self.tg.__aexit__(None, None, None)
        self.client.close()


async def amain() -> int:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)
    logging.getLogger().addFilter(RedactingFilter(settings.secrets))
    app = App(settings)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, app.stop_event.set)
        except NotImplementedError:
            pass
    await app.start()
    runner = web.AppRunner(build_app(app.store, settings.dashboard_password, lambda: app.worker_ids[-1:]))
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=settings.port)
    await site.start()
    log.info("web listening on 0.0.0.0:%s", settings.port)
    try:
        await app.stop_event.wait()
    finally:
        log.info("shutting down")
        await app.shutdown()
        await runner.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))
