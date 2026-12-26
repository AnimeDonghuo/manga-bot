"""Large-file upload path: MTProto via cbgram (pinned 3.1.9) logged in with the bot token.

Used only for files above the Bot API 50 MB limit. The session lives in memory (no session file on disk).
Requires TELEGRAM_API_ID and TELEGRAM_API_HASH. Not yet verified against live Telegram from the build sandbox.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from redact import redact

log = logging.getLogger("mtproto")


class MtprotoUploader:
    max_bytes = None  # this path has no 50 MB cap (per-file limits enforced by Telegram)

    def __init__(self, api_id: int, api_hash: str, bot_token: str, workdir: str, client: Any = None):
        self._api_id = api_id
        self._api_hash = api_hash
        self._bot_token = bot_token
        self._workdir = workdir
        self._client = client  # injectable for tests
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

    async def _resolve_peer(self, chat_id: str) -> Any:
        """Peer object to send to. A fresh (in-memory) MTProto session does not know
        a numeric channel id yet: sending straight to ``-100...`` fails with
        PEER_ID_INVALID. Fetching the chat once caches the peer (with access hash);
        fall back to a raw channels lookup, then to the raw id as a last resort."""
        key = str(chat_id)
        if key in self._peers:
            return self._peers[key]
        peer: Any = None
        try:
            peer = await self._client.get_chat(chat_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("mtproto: get_chat(%s) failed (%s); trying raw channel lookup",
                        chat_id, type(exc).__name__)
        if peer is None:
            peer = await self._peer_via_raw(chat_id)
        if peer is not None:
            self._peers[key] = peer
            return peer
        return chat_id

    async def _peer_via_raw(self, chat_id: str) -> Any | None:
        try:
            cid = int(chat_id)
            if cid > -1000000000000:  # only -100... channel/supergroup ids
                return None
            from pyrogram import raw
            channel_id = -(cid + 1000000000000)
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
            raise RuntimeError("MTProto upload failed: " + redact(exc, (self._bot_token, self._api_hash or ""))) from None
        if msg is None:
            raise RuntimeError("MTProto upload returned no message")
        file_id = getattr(getattr(msg, "video", None), "file_id", None)
        return UploadResult(message_id=int(msg.id), file_id=file_id)
