import asyncio
import importlib.metadata as md
import types

import pytest

import worker as wk
from config import ConfigError, Settings
from mtproto_uploader import MtprotoUploader

TOKEN = "123456789:AAFakeTokenForTestingOnly_abcdefghijk"
BASE = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHANNEL_ID": "-100", "OWNER_USER_ID": "1",
        "MONGODB_URI": "mongodb://x", "MONGODB_DB": "d"}


def test_pinned_cbgram_and_cbcrypto_import_and_versions():
    assert md.version("cbgram") == "3.1.9"
    assert md.version("cbcrypto") == "0.6.1"
    from pyrogram import Client  # provided by cbgram
    import cbcrypto  # noqa: F401
    assert Client is not None


def test_mtproto_requires_api_credentials():
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE, "LARGE_FILE_BACKEND": "mtproto"})
    s = Settings.from_env({**BASE, "LARGE_FILE_BACKEND": "mtproto", "TELEGRAM_API_ID": "12345", "TELEGRAM_API_HASH": "abc"})
    assert s.api_id == 12345 and s.large_file_backend == "mtproto"
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE, "LARGE_FILE_BACKEND": "weird"})


class FakeMsg:
    id = 4242
    class video:
        file_id = "BQACAgF"


class FakeStore:
    def __init__(self):
        self.data = {}

    def get_setting(self, key, default=""):
        return self.data.get(key, default)

    def set_setting(self, key, value):
        self.data[key] = value


class FakeClient:
    def __init__(self):
        self.started = 0
        self.stopped = 0
        self.calls = []
        self.fail = False
        self.fail_get_chat = False
        self.peer_invalid_once = False
        self.get_chat_calls = []
        self.chat_obj = types.SimpleNamespace(id=-1001234567890, access_hash=555)

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def get_chat(self, chat_id):
        self.get_chat_calls.append(chat_id)
        if self.fail_get_chat:
            raise RuntimeError("PEER_ID_INVALID")
        return self.chat_obj

    async def send_video(self, chat_id, **kw):
        if self.fail:
            raise RuntimeError("boom 123456789:AAFakeTokenForTestingOnly_abcdefghijk")
        if self.peer_invalid_once:
            self.peer_invalid_once = False
            raise RuntimeError("Telegram says: [400 PEER_ID_INVALID]")
        self.calls.append((chat_id, kw))
        return FakeMsg()


def test_mtproto_send_video_passes_metadata_and_returns_ids(tmp_path):
    fake = FakeClient()
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    res = asyncio.run(up.send_video("-100", str(video), duration=3, width=1280, height=720, caption="cap", thumb=None))
    assert res == wk.UploadResult(message_id=4242, file_id="BQACAgF")
    chat, kw = fake.calls[0]
    # The numeric channel id is resolved to a peer object before sending
    # (fresh MTProto sessions fail with PEER_ID_INVALID otherwise).
    assert fake.get_chat_calls == [-100]  # normalized to int (digit strings hit pyrogram's phone path)
    # Chat objects are unhashable in pyrogram internals: sends go by numeric id
    # (resolved from the peer cache that get_chat just populated), never the object.
    assert chat == -1001234567890 and chat is not fake.chat_obj
    assert kw["supports_streaming"] is True and kw["duration"] == 3
    assert kw["width"] == 1280 and kw["height"] == 720 and kw["video"] == str(video)


def test_mtproto_errors_are_redacted_and_client_started_once(tmp_path):
    fake = FakeClient()
    fake.fail = True
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(up.send_video("-100", str(video), duration=1, width=1, height=1, caption="", thumb=None))
    assert TOKEN not in str(exc.value)
    assert fake.started == 1


def test_routing_sends_small_files_to_bot_api_and_large_to_mtproto(tmp_path, monkeypatch):
    calls = []

    class Bot:
        max_bytes = wk.BOT_API_UPLOAD_LIMIT

        async def send_video(self, chat, path, **kw):
            calls.append("bot")
            return wk.UploadResult(1, "b")

    class MT:
        async def send_video(self, chat, path, **kw):
            calls.append("mtproto")
            return wk.UploadResult(2, "m")

    small = tmp_path / "s.mp4"
    small.write_bytes(b"0" * 100)
    big = tmp_path / "b.mp4"
    with open(big, "wb") as fh:
        fh.truncate(wk.BOT_API_UPLOAD_LIMIT + 1)
    up = wk.RoutingUploader(Bot(), MT())
    kw = dict(duration=1, width=1, height=1, caption="", thumb=None)
    assert asyncio.run(up.send_video("-1", str(small), **kw)).message_id == 1
    assert asyncio.run(up.send_video("-1", str(big), **kw)).message_id == 2
    assert calls == ["bot", "mtproto"]


def test_bot_only_mode_blocks_large_file_without_upload(tmp_path):
    big = tmp_path / "b.mp4"
    with open(big, "wb") as fh:
        fh.truncate(wk.BOT_API_UPLOAD_LIMIT + 1)

    class Bot:
        max_bytes = wk.BOT_API_UPLOAD_LIMIT
        async def send_video(self, *a, **k):
            raise AssertionError("must not be called")

    up = wk.RoutingUploader(Bot(), None)
    with pytest.raises(wk.LargeFileBackendUnavailable):
        asyncio.run(up.send_video("-1", str(big), duration=1, width=1, height=1, caption="", thumb=None))


def test_probe_returns_username_or_none(tmp_path):
    import types

    fake = FakeClient()
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake)
    assert asyncio.run(up.probe()) is None  # FakeClient has no .me
    fake.me = types.SimpleNamespace(username="weibo_dl_bot")
    assert asyncio.run(up.probe()) == "weibo_dl_bot"
    assert fake.started == 1  # session started once, reused


def test_peer_resolved_once_and_cached(tmp_path):
    fake = FakeClient()
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    kw = dict(duration=1, width=1, height=1, caption="", thumb=None)
    asyncio.run(up.send_video("-1001234567890", str(video), **kw))
    asyncio.run(up.send_video("-1001234567890", str(video), **kw))
    assert fake.get_chat_calls == [-1001234567890]  # resolved once (as int), then cached
    assert all(call[0] == -1001234567890 for call in fake.calls)  # numeric id, not Chat objects


def test_peer_fallback_to_raw_id_when_get_chat_fails(tmp_path):
    fake = FakeClient()
    fake.fail_get_chat = True  # no invoke() on the fake -> raw lookup also yields None
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    res = asyncio.run(up.send_video("-1001234567890", str(video), duration=1, width=1,
                                    height=1, caption="", thumb=None))
    assert res.message_id == 4242
    assert fake.calls[0][0] == -1001234567890 and isinstance(fake.calls[0][0], int)  # last-resort: numeric int id


def test_peer_persisted_in_store_and_reused_after_restart(tmp_path):
    import json

    store = FakeStore()
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    kw = dict(duration=1, width=1, height=1, caption="", thumb=None)

    # First process: resolves via get_chat and remembers the peer in the store.
    fake1 = FakeClient()
    up1 = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake1, store=store)
    asyncio.run(up1.send_video("-1001234567890", str(video), **kw))
    saved = json.loads(store.get_setting("mtproto_peer:-1001234567890"))
    assert saved == {"kind": "channel", "id": 1234567890, "access_hash": 555}

    # "Redeploy": a brand-new uploader/client reuses the saved peer without get_chat.
    fake2 = FakeClient()
    fake2.fail_get_chat = True  # would fail if it tried to resolve live
    up2 = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake2, store=store)
    res = asyncio.run(up2.send_video("-1001234567890", str(video), **kw))
    assert res.message_id == 4242
    assert fake2.get_chat_calls == []
    peer = fake2.calls[0][0]
    # Sends always use a primitive id (this fork crashes hashing peer objects).
    assert peer == -1001234567890 and isinstance(peer, int)


def test_stale_saved_peer_is_forgotten_and_refreshed_on_peer_invalid(tmp_path):
    import json

    store = FakeStore()
    store.set_setting("mtproto_peer:-1001234567890",
                      json.dumps({"channel_id": 1234567890, "access_hash": 999}))  # stale hash
    fake = FakeClient()
    fake.peer_invalid_once = True  # first send with the stale peer -> PEER_ID_INVALID
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake, store=store)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    res = asyncio.run(up.send_video("-1001234567890", str(video), duration=1, width=1,
                                    height=1, caption="", thumb=None))
    assert res.message_id == 4242
    # Retried with the freshly resolved peer (by numeric id); store holds the new hash.
    assert fake.calls[0][0] == -1001234567890
    assert json.loads(store.get_setting("mtproto_peer:-1001234567890"))["access_hash"] == 555


def test_sendable_always_returns_primitive():
    import types as _t

    s = MtprotoUploader._sendable
    assert s(_t.SimpleNamespace(channel_id=1234567890, access_hash=1)) == -1001234567890
    assert s(_t.SimpleNamespace(user_id=4242, access_hash=1)) == 4242
    assert s(_t.SimpleNamespace(id=-1001234567890)) == -1001234567890
    assert s(_t.SimpleNamespace(id=4242)) == 4242
    assert s(4242) == 4242 and s("-1001234567890") == -1001234567890 and s("1685470205") == 1685470205 and s("@someone") == "@someone"


def test_routing_large_files_go_to_owner_dm(tmp_path):
    chats = {}

    class Bot:
        max_bytes = wk.BOT_API_UPLOAD_LIMIT

        async def send_video(self, chat, path, **kw):
            chats["bot"] = chat
            return wk.UploadResult(1, "b")

    class MT:
        async def send_video(self, chat, path, **kw):
            chats["mt"] = chat
            return wk.UploadResult(2, "m")

    kw = dict(duration=1, width=1, height=1, caption="", thumb=None)
    up = wk.RoutingUploader(Bot(), MT(), large_file_chat_id="1685470205")

    small = tmp_path / "s.mp4"
    small.write_bytes(b"0" * 100)
    big = tmp_path / "b.mp4"
    with open(big, "wb") as fh:
        fh.truncate(wk.BOT_API_UPLOAD_LIMIT + 1)

    assert asyncio.run(up.send_video("-100777", str(small), **kw)).message_id == 1
    assert chats["bot"] == "-100777"  # <=50MB still goes to the channel
    assert asyncio.run(up.send_video("-100777", str(big), **kw)).message_id == 2
    assert chats["mt"] == "1685470205"  # >50MB goes to the owner DM, not the channel


class OwnerFakeClient(FakeClient):
    """Bot session that cannot get_chat(OWNER) and whose GetUsers(0) yields no
    access hash — the owner peer only exists in the session dialogs."""

    OWNER = 1685470205

    def __init__(self):
        super().__init__()
        self.primed = []
        self.invoked = []

    async def fetch_peers(self, peers):
        self.primed.extend(peers)

    async def invoke(self, func):
        name = type(func).__name__
        self.invoked.append(name)
        if name == "GetUsers":
            return types.SimpleNamespace(users=[types.SimpleNamespace(id=self.OWNER, access_hash=0)])
        if name == "GetDialogs":
            return types.SimpleNamespace(
                users=[types.SimpleNamespace(id=self.OWNER, access_hash=999)], chats=[])
        raise RuntimeError(name)


def test_owner_dm_peer_harvested_from_dialogs_primed_and_sent_as_int(tmp_path):
    fake = OwnerFakeClient()
    fake.fail_get_chat = True
    store = FakeStore()
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake, store=store)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    # Owner DM arrives as a numeric STRING (RoutingUploader passes str(OWNER_USER_ID)).
    res = asyncio.run(up.send_video("1685470205", str(video), duration=1, width=1,
                                    height=1, caption="", thumb=None))
    assert res.message_id == 4242
    assert fake.invoked == ["GetUsers", "GetDialogs"]  # dialogs saved the day
    assert any(getattr(p, "id", None) == OwnerFakeClient.OWNER
               and getattr(p, "access_hash", None) == 999 for p in fake.primed)
    sent = fake.calls[0][0]
    assert sent == OwnerFakeClient.OWNER and isinstance(sent, int)  # never the digit string
    import json
    assert json.loads(store.get_setting("mtproto_peer:1685470205")) == {
        "kind": "user", "id": OwnerFakeClient.OWNER, "access_hash": 999}


def test_persisted_owner_peer_is_primed_after_restart(tmp_path):
    import json

    store = FakeStore()
    store.set_setting("mtproto_peer:1685470205",
                      json.dumps({"kind": "user", "id": OwnerFakeClient.OWNER, "access_hash": 999}))
    fake = OwnerFakeClient()
    fake.fail_get_chat = True  # would fail if it tried to resolve live
    up = MtprotoUploader(12345, "hash", TOKEN, workdir=str(tmp_path), client=fake, store=store)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    res = asyncio.run(up.send_video("1685470205", str(video), duration=1, width=1,
                                    height=1, caption="", thumb=None))
    assert res.message_id == 4242
    assert fake.get_chat_calls == []  # remembered peer reused
    assert len(fake.primed) == 1 and type(fake.primed[0]).__name__ == "User"
    assert fake.primed[0].id == OwnerFakeClient.OWNER and fake.primed[0].access_hash == 999
    assert fake.calls[0][0] == OwnerFakeClient.OWNER
