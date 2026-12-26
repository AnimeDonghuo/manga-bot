"""Large-file upload path: MTProto via cbgram (pinned 3.1.9) logged in with the bot token.

Used only for files above the Bot API 50 MB limit. The session lives in memory (no session file
on disk), so resolved peers (channel and owner DM alike) are persisted in MongoDB (via the store's settings) on first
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
    def _peer_parts(cls, peer: Any) -> dict[str, Any] | None:
        """{"kind": "channel"|"user", "id": int, "access_hash": int} from a raw peer
        or a pyrogram Chat/User (pyrogram Chat/User objects carry no access_hash,
        so those return None here and the raw-lookup harvest provides it)."""
        access_hash = getattr(peer, "access_hash", None)
        if not access_hash:
            return None
        try:
            access_hash = int(access_hash)
            name = type(peer).__name__
            if name in ("Channel", "ChannelForbidden"):
                pid = getattr(peer, "id", None)
                return {"kind": "channel", "id": int(pid), "access_hash": access_hash} if pid else None
            channel_id = getattr(peer, "channel_id", None)
            if channel_id:
                return {"kind": "channel", "id": int(channel_id), "access_hash": access_hash}
            if name == "User":
                pid = getattr(peer, "id", None)
                return {"kind": "user", "id": int(pid), "access_hash": access_hash} if pid else None
            user_id = getattr(peer, "user_id", None)
            if user_id:
                return {"kind": "user", "id": int(user_id), "access_hash": access_hash}
            pid = getattr(peer, "id", None)
            if isinstance(pid, int) and pid:
                if pid < 0:
                    channel = cls._positive_channel_id(pid)
                    return {"kind": "channel", "id": channel, "access_hash": access_hash} if channel else None
                return {"kind": "user", "id": pid, "access_hash": access_hash}
        except (TypeError, ValueError):
            return None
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
            access_hash = int(data["access_hash"])
            if data.get("kind") == "user":
                return raw_types.types.InputPeerUser(user_id=int(data["id"]), access_hash=access_hash)
            channel_id = int(data.get("id") or data["channel_id"])  # legacy shape w/o kind/id
            return raw_types.types.InputPeerChannel(channel_id=channel_id, access_hash=access_hash)
        except Exception as exc:  # noqa: BLE001 - a bad saved value just triggers re-resolution
            log.debug("mtproto: saved peer for %s unusable: %s", chat_id, type(exc).__name__)
            return None

    @classmethod
    def _sendable(cls, peer: Any) -> Any:
        """Primitive peer id safe to pass to pyrogram send methods.

        This cbgram fork crashes with ``unhashable type`` when send internals
        receive ``Chat``/``User``/raw ``InputPeer*`` objects, so sends always use
        plain ints (channel ``-100...`` form or positive user id); the peer cache
        primed by the resolution lookups makes those resolve server-side objects.
        """
        if isinstance(peer, int):
            return peer
        if isinstance(peer, str):
            return cls._numeric_id(peer)
        channel_id = getattr(peer, "channel_id", None)
        if isinstance(channel_id, int):
            return -(channel_id + 1000000000000)
        user_id = getattr(peer, "user_id", None)
        if isinstance(user_id, int):
            return user_id
        pid = getattr(peer, "id", None)
        if isinstance(pid, int):
            return pid
        return peer

    def _save_peer(self, chat_id: str, peer: Any) -> None:
        self._peers[str(chat_id)] = self._sendable(peer)
        if self._store is None:
            return
        parts = self._peer_parts(peer)
        if parts is None:
            return
        try:
            self._store.set_setting(self._setting_key(chat_id), json.dumps(parts))
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            log.debug("mtproto: could not persist peer for %s: %s", chat_id, type(exc).__name__)

    def _forget_peer(self, chat_id: str) -> None:
        self._peers.pop(str(chat_id), None)
        if self._store is not None:
            try:
                self._store.set_setting(self._setting_key(chat_id), "")
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _numeric_id(chat_id: Any) -> Any:
        """int form of a numeric chat id ('1685…' / '-100…'), else unchanged.

        Digit *strings* must never reach pyrogram: its resolve_peer treats a
        numeric string as a phone number (contacts.ResolvePhone) and the send
        dies with PEER_ID_INVALID — the owner-DM failure mode.
        """
        if isinstance(chat_id, int):
            return chat_id
        if isinstance(chat_id, str):
            s = chat_id.strip()
            digits = s[1:] if s[:1] in ("+", "-") else s
            if digits.isdigit():
                return int(s)
        return chat_id

    def _synth_raw_peer(self, parts: dict[str, Any]) -> Any | None:
        """Minimal raw User/Channel carrying a harvested (id, access_hash) for fetch_peers."""
        try:
            from pyrogram import raw
            if parts.get("kind") == "user":
                return raw.types.User(id=int(parts["id"]), access_hash=int(parts["access_hash"]), first_name="")
            return raw.types.Channel(id=int(parts["id"]), access_hash=int(parts["access_hash"]), title="",
                                     photo=raw.types.ChatPhotoEmpty(), date=0)
        except Exception:  # noqa: BLE001 - priming is best-effort; the send may still resolve live
            return None

    async def _prime_peer(self, peer: Any) -> None:
        """Store a harvested raw peer in pyrogram's peer storage (when available),
        so a later send by plain int id resolves locally instead of re-resolving."""
        fetch = getattr(self._client, "fetch_peers", None)
        if fetch is None or peer is None:
            return
        try:
            await fetch([peer])
        except Exception as exc:  # noqa: BLE001
            log.debug("mtproto: fetch_peers priming failed (%s)", type(exc).__name__)

    async def _resolve_peer(self, chat_id: str) -> Any:
        """Peer to send to: memory cache -> MongoDB saved peer -> live lookups."""
        chat_id = self._numeric_id(chat_id)
        key = str(chat_id)
        if key in self._peers:
            return self._peers[key]
        peer = self._load_persisted_peer(chat_id)
        if peer is not None:
            sendable = self._sendable(peer)
            self._peers[key] = sendable
            parts = self._peer_parts(peer)
            if parts:
                await self._prime_peer(self._synth_raw_peer(parts))
            log.debug("mtproto: using remembered peer for %s", chat_id)
            return sendable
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
                    await self._prime_peer(harvested)
                    self._save_peer(chat_id, harvested)
            return self._sendable(peer)
        peer = await self._peer_via_raw(chat_id)
        if peer is None:
            peer = await self._peer_via_dialogs(chat_id)
        if peer is not None:
            await self._prime_peer(peer)
            self._save_peer(chat_id, peer)
            return self._sendable(peer)
        return chat_id

    async def _peer_via_raw(self, chat_id: str) -> Any | None:
        channel_id = self._positive_channel_id(chat_id)
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            cid = None
        try:
            from pyrogram import raw
            if channel_id is not None:
                result = await self._client.invoke(
                    raw.functions.channels.GetChannels(
                        id=[raw.types.InputChannel(channel_id=channel_id, access_hash=0)]))
                for chat in getattr(result, "chats", []) or []:
                    access_hash = getattr(chat, "access_hash", None)
                    if access_hash:
                        return chat  # full raw Channel (fetch_peers-primable, persistable)
            elif cid is not None and cid > 0:  # user peer (e.g. owner DM)
                result = await self._client.invoke(
                    raw.functions.users.GetUsers(
                        id=[raw.types.InputUser(user_id=cid, access_hash=0)]))
                for user in getattr(result, "users", []) or []:
                    access_hash = getattr(user, "access_hash", None)
                    if access_hash:
                        return user  # full raw User (fetch_peers-primable, persistable)
        except Exception as exc:  # noqa: BLE001
            log.debug("mtproto: raw peer lookup for %s failed: %s", chat_id, type(exc).__name__)
        return None

    async def _peer_via_dialogs(self, chat_id: str) -> Any | None:
        """Harvest the full raw peer from the bot session's dialogs.

        Covers the owner DM too (the users list): the owner has an open DM
        with the bot, so their User object with access_hash is in the dialogs
        even when users.GetUsers(access_hash=0) yields no usable hash.
        """
        channel_id = self._positive_channel_id(chat_id)
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            cid = None
        if channel_id is None and cid is None:
            return None
        try:
            from pyrogram import raw
            result = await self._client.invoke(
                raw.functions.messages.GetDialogs(
                    offset_date=0, offset_id=0,
                    offset_peer=raw.types.InputPeerEmpty(), limit=100, hash=0))
            for user in getattr(result, "users", []) or []:
                if (cid is not None and cid > 0 and getattr(user, "id", None) == cid
                        and getattr(user, "access_hash", None)):
                    return user
            for chat in getattr(result, "chats", []) or []:
                if (channel_id is not None and getattr(chat, "id", None) == channel_id
                        and getattr(chat, "access_hash", None)):
                    return chat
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
