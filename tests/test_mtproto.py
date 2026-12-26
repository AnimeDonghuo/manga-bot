import asyncio
import importlib.metadata as md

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


class FakeClient:
    def __init__(self):
        self.started = 0
        self.stopped = 0
        self.calls = []
        self.fail = False

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def send_video(self, chat_id, **kw):
        if self.fail:
            raise RuntimeError("boom 123456789:AAFakeTokenForTestingOnly_abcdefghijk")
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
    assert chat == "-100" and kw["supports_streaming"] is True and kw["duration"] == 3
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
