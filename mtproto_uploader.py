"""Large-file upload path: MTProto via cbgram (pinned 3.1.9) logged in with the bot token.

Used only for files above the Bot API 50 MB limit. The session lives in memory (no session file
on disk), so the *channel peer* is persisted in MongoDB (via the store's settings) on first
successful resolution and reused after every redeploy. Requires TELEGRAM_API_ID and
TELEGRAM_API_HASH. Not yet verified against live Telegram from the build sandbox.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from redact import redact

log = logging.getLogger("mtproto")


class MtprotoUploader:
    max_bytes = None  # this path has no 50 MB cap (per-file limits enforced by Telegram)

    def __init__(self, api_id: int, api_hash: str, bot_token: str, workdir: str, client: Any = None,
                 store: Any = None):
        self._api_id = api_id
        self._api_hash = api_hash
        self._bot_token = bot_token
        self._workdir = workdir
        self._client = client  # injectable for tests
        self._store = store    # optional: persists resolved peers across restarts (MongoDB settings)
        self._lock = asyncio.Lock()
        self._started = False
        self._peers: dict[str, Any] = {}  # chat_id -> resolved peer (session cache)

    def _make_client(self) -> Any:
        from pyrogram import Client  # provided by the cbgram distribution
        return Client(
            "weibo-bot-mtproto",
            api_id=self._api_id,
            api_hash=self._api_hash,
            bot_token=self._bot_token,
            in_memory=True,        # no session file written to disk
            no_updates=True,       # we never receive updates on this client
            workdir=self._workdir,
            # no proxy: the web-proxy carrier and stream server are never enabled by this code
        )

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return
            if self._client is None:
                self._client = self._make_client()
            await self._client.start()
            self._started = True

    async def probe(self) -> str | None:
        """Start the session (if needed) and return the bot username, to verify the
        api_id/api_hash + bot-token login works. Raises on failure (caller logs)."""
        await self.start()
        me = getattr(self._client, "me", None)
        return getattr(me, "username", None) if me else None

    async def stop(self) -> None:
        async with self._lock:
            if self._started and self._client is not None:
                await self._client.stop()
            self._started = False

    # ------------------------------------------------------------- peer handling
    # A fresh (in-memory) MTProto session does not know a numeric channel id:
    # sending straight to ``-100...`` fails with PEER_ID_INVALID. The peer must be
    # resolved once (the bot must be a channel admin for any lookup to succeed);
    # the result is then remembered in MongoDB so redeploys don't forget it.

    @staticmethod
    def _positive_channel_id(chat_id: Any) -> int | None:
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            return None
        return -(cid + 1000000000000) if cid < -1000000000000 else None

    @classmethod
    def _peer_parts(cls, peer: Any) -> tuple[int, int] | None:
        """(positive channel_id, access_hash) from a raw peer or a pyrogram Chat."""
        channel_id = getattr(peer, "channel_id", None)
        if channel_id is None:
            channel_id = cls._positive_channel_id(getattr(peer, "id", None))
        access_hash = getattr(peer, "access_hash", None)
        if channel_id is None or not access_hash:
            return None
        try:
            return int(channel_id), int(access_hash)
        except (TypeError, ValueError):
            return None

    def _setting_key(self, chat_id: str) -> str:
        return f"mtproto_peer:{chat_id}"

    def _load_persisted_peer(self, chat_id: str) -> Any | None:
        if self._store is None:
            return None
        try:
            raw = self._store.get_setting(self._setting_key(chat_id), "")
            if not raw:
                return None
            data = json.loads(raw)
            from pyrogram import raw as raw_types
            return raw_types.types.InputPeerChannel(channel_id=int(data["channel_id"]),
                                                    access_hash=int(data["access_hash"]))
        except Exception as exc:  # noqa: BLE001 - a bad saved value just triggers re-resolution
            log.debug("mtproto: saved peer for %s unusable: %s", chat_id, type(exc).__name__)
            return None

    @staticmethod
    def _sendable(peer: Any) -> Any:
        """Form of the peer that is safe to pass to pyrogram send methods.

        A pyrogram ``Chat`` object is unhashable and crashes send internals
        (``unhashable type: 'Chat'``); after ``get_chat`` the numeric id resolves
        from pyrogram's peer cache. Raw ``InputPeerChannel`` objects (which carry
        ``channel_id``) are passed through unchanged.
        """
        if hasattr(peer, "channel_id"):
            return peer
        pid = getattr(peer, "id", None)
        return pid if isinstance(pid, int) else peer

    def _save_peer(self, chat_id: str, peer: Any) -> None:
        self._peers[str(chat_id)] = self._sendable(peer)
        if self._store is None:
            return
        parts = self._peer_parts(peer)
        if parts is None:
            return
        try:
            self._store.set_setting(self._setting_key(chat_id),
                                    json.dumps({"channel_id": parts[0], "access_hash": parts[1]}))
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            log.debug("mtproto: could not persist peer for %s: %s", chat_id, type(exc).__name__)

    def _forget_peer(self, chat_id: str) -> None:
        self._peers.pop(str(chat_id), None)
        if self._store is not None:
            try:
                self._store.set_setting(self._setting_key(chat_id), "")
            except Exception:  # noqa: BLE001
                pass

    async def _resolve_peer(self, chat_id: str) -> Any:
        """Peer to send to: memory cache -> MongoDB saved peer -> live lookups."""
        key = str(chat_id)
        if key in self._peers:
            return self._peers[key]
        peer = self._load_persisted_peer(chat_id)
        if peer is not None:
            self._peers[key] = peer
            log.debug("mtproto: using remembered peer for %s", chat_id)
            return peer
        try:
            peer = await self._client.get_chat(chat_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("mtproto: get_chat(%s) failed (%s); trying raw channel lookup",
                        chat_id, type(exc).__name__)
            peer = None
        if peer is not None:
            self._save_peer(chat_id, peer)
            if self._peer_parts(peer) is None:
                harvested = await self._peer_via_raw(chat_id)  # for an access hash to persist
                if harvested is not None:
                    self._save_peer(chat_id, harvested)
            return self._sendable(peer)
        peer = await self._peer_via_raw(chat_id)
        if peer is None:
            peer = await self._peer_via_dialogs(chat_id)
        if peer is not None:
            self._save_peer(chat_id, peer)
            return peer
        return chat_id

    async def _peer_via_raw(self, chat_id: str) -> Any | None:
        channel_id = self._positive_channel_id(chat_id)
        if channel_id is None:
            return None
        try:
            from pyrogram import raw
            result = await self._client.invoke(
                raw.functions.channels.GetChannels(
                    id=[raw.types.InputChannel(channel_id=channel_id, access_hash=0)]))
            for chat in getattr(result, "chats", []) or []:
                access_hash = getattr(chat, "access_hash", None)
                if access_hash:
                    return raw.types.InputPeerChannel(channel_id=channel_id, access_hash=access_hash)
        except Exception as exc:  # noqa: BLE001
            log.debug("mtproto: raw channel lookup for %s failed: %s", chat_id, type(exc).__name__)
        return None

    async def _peer_via_dialogs(self, chat_id: str) -> Any | None:
        channel_id = self._positive_channel_id(chat_id)
        if channel_id is None:
            return None
        try:
            from pyrogram import raw
            result = await self._client.invoke(
                raw.functions.messages.GetDialogs(
                    offset_date=0, offset_id=0,
                    offset_peer=raw.types.InputPeerEmpty(), limit=100, hash=0))
            for chat in getattr(result, "chats", []) or []:
                if getattr(chat, "id", None) == channel_id and getattr(chat, "access_hash", None):
                    return raw.types.InputPeerChannel(channel_id=channel_id,
                                                      access_hash=int(chat.access_hash))
        except Exception as exc:  # noqa: BLE001
            log.debug("mtproto: dialogs lookup for %s failed: %s", chat_id, type(exc).__name__)
        return None

    async def send_video(self, chat_id: str, path: str, *, duration: int, width: int, height: int,
                         caption: str, thumb: str | None) -> Any:
        from worker import UploadResult  # local import avoids a cycle
        await self.start()
        peer = await self._resolve_peer(chat_id)
        try:
            msg = await self._client.send_video(
                peer, video=path, duration=duration, width=width, height=height,
                caption=caption, thumb=thumb, supports_streaming=True,
            )
        except Exception as exc:  # noqa: BLE001
            if "PEER_ID_INVALID" not in str(exc):
                raise RuntimeError("MTProto upload failed: " + redact(exc, (self._bot_token, self._api_hash or ""))) from None
            # Stale remembered peer: forget it, resolve fresh, retry exactly once.
            log.warning("mtproto: PEER_ID_INVALID for %s - forgetting saved peer and re-resolving", chat_id)
            self._forget_peer(chat_id)
            peer = await self._resolve_peer(chat_id)
            try:
                msg = await self._client.send_video(
                    peer, video=path, duration=duration, width=width, height=height,
                    caption=caption, thumb=thumb, supports_streaming=True,
                )
            except Exception as exc2:  # noqa: BLE001
                raise RuntimeError("MTProto upload failed: " + redact(exc2, (self._bot_token, self._api_hash or ""))) from None
        if msg is None:
            raise RuntimeError("MTProto upload returned no message")
        file_id = getattr(getattr(msg, "video", None), "file_id", None)
        return UploadResult(message_id=int(msg.id), file_id=file_id)
