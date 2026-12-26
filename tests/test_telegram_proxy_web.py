import asyncio
import json
import os
import stat
import subprocess
import sys

import mongomock
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import proxy_pool as pp
import store as st
import worker as wk
from store import Store
from telegram_api import FileTooLargeForBotApi, TelegramClient, TelegramError
from web import build_app

TOKEN = "123456789:AAFakeTokenForTestingOnly_abcdefghijk"


def run(coro):
    return asyncio.run(coro)


async def _server(handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    return server


def test_bot_api_retries_flood_wait_then_succeeds_and_redacts_errors(tmp_path, monkeypatch):
    calls = {"n": 0}
    seen_paths = []

    async def handler(request):
        seen_paths.append(request.path)
        if request.path.endswith("/sendMessage"):
            calls["n"] += 1
            if calls["n"] == 1:
                return web.json_response({"ok": False, "error_code": 429, "description": "Too Many Requests",
                                          "parameters": {"retry_after": 0}}, status=429)
            body = await request.json()
            return web.json_response({"ok": True, "result": {"message_id": 7, "text": body["text"]}})
        if request.path.endswith("/getMe"):
            return web.json_response({"ok": False, "description": f"bad token {TOKEN}"}, status=401)
        return web.json_response({"ok": False, "description": "nope"}, status=404)

    async def go():
        server = await _server(handler)
        try:
            base = str(server.make_url("")).rstrip("/")
            async with TelegramClient(TOKEN, api_base=base) as tg:
                msg = await tg.send_text("-100", "exact  text \n\n 🎬")
                assert msg["text"] == "exact  text \n\n 🎬"
                with pytest.raises(TelegramError) as exc:
                    await tg.get_me()
                assert TOKEN not in str(exc.value) and "<redacted>" in str(exc.value)
                assert exc.value.permanent is True
        finally:
            await server.close()
    run(go())
    assert calls["n"] == 2  # one FloodWait, one success


def test_oversized_file_is_rejected_before_any_request(tmp_path):
    big = tmp_path / "big.mp4"
    with open(big, "wb") as fh:
        fh.truncate(wk.BOT_API_UPLOAD_LIMIT + 1)
    hits = []

    async def handler(request):
        hits.append(request.path)
        return web.json_response({"ok": True, "result": {}})

    async def go():
        server = await _server(handler)
        try:
            base = str(server.make_url("")).rstrip("/")
            async with TelegramClient(TOKEN, api_base=base) as tg:
                with pytest.raises(FileTooLargeForBotApi):
                    await tg.send_video("-100", str(big), duration=1, width=1, height=1)
        finally:
            await server.close()
    run(go())
    assert hits == []  # nothing was sent; the job is blocked upstream, never silently truncated


def test_send_video_sends_metadata_streaming_and_thumbnail(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 2048)
    thumb = tmp_path / "t.jpg"
    thumb.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
    captured = {}

    async def handler(request):
        reader = await request.multipart()
        fields = {}
        async for part in reader:
            if part.filename:
                fields[part.name] = part.filename
            else:
                fields[part.name] = await part.text()
        captured.update(fields)
        return web.json_response({"ok": True, "result": {"message_id": 9, "video": {"file_id": "F1"}}})

    async def go():
        server = await _server(handler)
        try:
            base = str(server.make_url("")).rstrip("/")
            async with TelegramClient(TOKEN, api_base=base) as tg:
                res = await tg.send_video("-100", str(video), duration=3, width=1280, height=720,
                                          caption="720p30", thumb_path=str(thumb))
                assert res["message_id"] == 9
        finally:
            await server.close()
    run(go())
    assert captured["duration"] == "3" and captured["width"] == "1280" and captured["height"] == "720"
    assert captured["supports_streaming"] == "true"
    assert captured["thumbnail"] == "t.jpg" and captured["video"] == "v.mp4"


# ----------------------------------------------------------------- proxies

def test_proxy_file_validation_and_dedupe(tmp_path, capsys):
    f = tmp_path / "proxies.txt"
    f.write_text("# comment\nhttp://u:p@10.0.0.1:8080\nsocks5://10.0.0.2:1080\nsocks5://10.0.0.2:1080\n"
                 "ftp://10.0.0.3:21\nnot-a-proxy\nhttp://10.0.0.4\n\n")
    proxies = pp.load_proxy_file(str(f))
    assert proxies == ["http://u:p@10.0.0.1:8080", "socks5://10.0.0.2:1080"]
    err = capsys.readouterr().err
    assert "p@" not in err and "unsupported" in err


def test_safe_line_redacts_credentials():
    r = pp.CheckResult("socks5://alice:hunter2@10.0.0.1:1080", False, "weibo_page", "timeout")
    assert "hunter2" not in r.safe_line() and "alice" not in r.safe_line()


def test_pool_is_written_owner_only_and_atomic(tmp_path):
    path = tmp_path / "proxy_pool.json"
    pp.save_pool(str(path), [{"url": "http://10.0.0.1:8080"}])
    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600
    assert pp.load_pool(str(path)) == ["http://10.0.0.1:8080"]


def test_failed_proxy_is_never_added_to_pool(tmp_path):
    """A proxy that cannot reach anything fails at the connect stage and is excluded."""
    proxy_file = tmp_path / "proxies.txt"
    proxy_file.write_text("http://127.0.0.1:9\nsocks5://127.0.0.1:9\n")
    pool = tmp_path / "proxy_pool.json"
    env = dict(os.environ)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, os.path.join(root, "proxy_pool.py"), "check", "--proxy-file", str(proxy_file),
                          "--pool", str(pool)], capture_output=True, text=True, timeout=240, env=env)
    assert out.returncode == 2
    assert "FAIL" in out.stdout and "saved 0/2" in out.stdout
    assert json.loads(pool.read_text())["proxies"] == []
    assert "127.0.0.1:9" in out.stdout  # no creds in these, host shown is fine


def test_selector_tries_direct_before_saved_proxies(tmp_path):
    pool = tmp_path / "p.json"
    pp.save_pool(str(pool), [{"url": "socks5://10.1.1.1:1080"}])
    sel = pp.ProxySelector(str(pool))
    assert sel.candidates() == [None, "socks5://10.1.1.1:1080"]


# ----------------------------------------------------------------- web

class _Hb:
    pass


def _web_store():
    s = Store(mongomock.MongoClient()["web"])
    s.ensure_indexes()
    return s


def test_healthz_is_200_and_dashboard_requires_owner_auth():
    import base64
    from aiohttp.test_utils import TestClient

    store = _web_store()
    store.enqueue("7453780346", "1", "video:1080p30-avc1", {"label": "x"})
    store.jobs.update_one({"_id": "7453780346:1:video:1080p30-avc1"},
                          {"$set": {"status": st.FAILED, "error": f"boom {TOKEN} mongodb://u:pw@host/db"}})
    app = build_app(store, dashboard_password="s3cret-pass", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            h = await c.get("/healthz")
            assert h.status == 200 and (await h.json()) == {"status": "ok"}
            assert (await c.get("/dashboard")).status == 401
            bad = base64.b64encode(b"owner:wrong").decode()
            assert (await c.get("/dashboard", headers={"Authorization": f"Basic {bad}"})).status == 401
            good = base64.b64encode(b"owner:s3cret-pass").decode()
            r = await c.get("/dashboard", headers={"Authorization": f"Basic {good}"})
            assert r.status == 200
            body = await r.text()
            assert TOKEN not in body and "u:pw" not in body and "s3cret-pass" not in body
            assert "7453780346:1" in body
            ready = await c.get("/readyz")
            assert ready.status == 503  # no live worker heartbeat yet
    run(go())


def test_dashboard_disabled_without_password():
    from aiohttp.test_utils import TestClient
    app = build_app(_web_store(), dashboard_password=None, worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/dashboard")).status == 503
    run(go())


def test_readyz_ok_with_fresh_heartbeat():
    from aiohttp.test_utils import TestClient
    store = _web_store()
    store.heartbeat("w-live")
    app = build_app(store, dashboard_password=None, worker_ids=lambda: ["w-live"])

    async def go():
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/readyz")
            assert r.status == 200 and (await r.json())["ready"] is True
    run(go())


def test_root_is_200_for_unauthenticated_probes_and_dashboard_for_owner():
    import base64
    from aiohttp.test_utils import TestClient
    store = _web_store()
    store.enqueue("7453780346", "2", "text", {})
    app = build_app(store, dashboard_password="pw-123456", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            probe = await c.get("/")
            assert probe.status == 200
            body = await probe.text()
            assert "7453780346" not in body and "queued" not in body  # no data without login
            ok = base64.b64encode(b"owner:pw-123456").decode()
            dash = await c.get("/", headers={"Authorization": f"Basic {ok}"})
            assert dash.status == 200 and "7453780346" in await dash.text()
    run(go())


def test_root_is_503_html_free_when_dashboard_disabled_but_still_probe_safe():
    from aiohttp.test_utils import TestClient
    app = build_app(_web_store(), dashboard_password=None, worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/")).status == 200
    run(go())


def test_telegram_409_conflict_backs_off_instead_of_hammering():
    import main as main_mod

    class Conflict(Exception):
        code = 409

    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)
        raise SystemExit  # stop the loop after the first backoff

    class FakeTg:
        async def get_updates(self, offset):
            raise Conflict("getUpdates failed (409)")

    class Settings:
        secrets = ()

    app = main_mod.App.__new__(main_mod.App)
    app.stop_event = asyncio.Event()
    app.tg = FakeTg()
    app.router = object()
    app.s = Settings()
    app.store = type("S", (), {"get_offset": lambda self: 0})()
    orig = main_mod.asyncio.sleep
    main_mod.asyncio.sleep = fake_sleep
    try:
        with pytest.raises(SystemExit):
            run(app._telegram_loop())
    finally:
        main_mod.asyncio.sleep = orig
    assert sleeps == [30]


def test_root_browser_redirects_to_dashboard_and_probes_stay_safe():
    from aiohttp.test_utils import TestClient
    store = _web_store()
    store.enqueue("7453780346", "3", "text", {})
    app = build_app(store, dashboard_password="pw-123456", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            # Browser opening the service URL lands on the dashboard login, not raw JSON.
            browser = await c.get("/", headers={"Accept": "text/html,application/xhtml+xml"},
                                  allow_redirects=False)
            assert browser.status == 302 and browser.headers.get("Location") == "/dashboard/login"
            # Non-HTML clients get a data-free landing page (200), never feed/job data.
            landing = await c.get("/")
            assert landing.status == 200
            body = await landing.text()
            assert "Open owner dashboard" in body and "DASHBOARD_PASSWORD" in body
            assert "7453780346" not in body
            # JSON clients keep the old probe-safe contract.
            js = await c.get("/", headers={"Accept": "application/json"})
            assert js.status == 200
            assert (await js.json()) == {"status": "ok", "dashboard": "owner login required"}
            # Cancelled Basic-auth prompt shows a helpful HTML 401 page, still challenged.
            dash = await c.get("/dashboard")
            assert dash.status == 401 and "text/html" in dash.content_type
            assert "Owner login required" in await dash.text()
    run(go())


def test_root_when_dashboard_disabled_tells_owner_to_set_password():
    from aiohttp.test_utils import TestClient
    app = build_app(_web_store(), dashboard_password=None, worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            r = await c.get("/", headers={"Accept": "text/html"})
            assert r.status == 200  # still probe-safe, no redirect into a disabled dashboard
            body = await r.text()
            assert "Dashboard disabled" in body and "DASHBOARD_PASSWORD" in body
    run(go())


def test_dashboard_password_only_login_form_and_cookie():
    from aiohttp.test_utils import TestClient
    store = _web_store()
    store.enqueue("7453780346", "4", "text", {})
    app = build_app(store, dashboard_password="pw-123456", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            # Password-only form: no username field anywhere.
            page = await c.get("/dashboard/login")
            assert page.status == 200
            body = await page.text()
            assert 'name="password"' in body and 'name="username"' not in body
            assert 'action="/dashboard/login"' in body
            # Wrong password: back to the form with an error, still 401.
            bad = await c.post("/dashboard/login", data={"password": "wrong"})
            assert bad.status == 401 and "Wrong password" in await bad.text()
            # Right password: signed session cookie + redirect to the dashboard.
            ok = await c.post("/dashboard/login", data={"password": "pw-123456"},
                              allow_redirects=False)
            assert ok.status == 302 and ok.headers.get("Location") == "/dashboard"
            set_cookie = ok.headers.get("Set-Cookie", "")
            assert "dashboard_session=" in set_cookie and "httponly" in set_cookie.lower()
            cookie = set_cookie.split(";")[0]
            # Cookie alone (no Authorization header) opens the dashboard...
            dash = await c.get("/dashboard", headers={"Cookie": cookie})
            assert dash.status == 200 and "Proxies" in await dash.text()
            # ...and authorizes the proxies API the dashboard JS calls.
            r = await c.post("/dashboard/proxies", headers={"Cookie": cookie},
                             json={"text": "socks5://10.0.0.7:1080"})
            assert r.status == 200 and (await r.json())["added"] == 1
            # Root with the cookie serves the dashboard directly (no redirect loop).
            root = await c.get("/", headers={"Cookie": cookie, "Accept": "text/html"},
                               allow_redirects=False)
            assert root.status == 200
            # Logout clears the cookie and returns to the login form.
            out = await c.get("/dashboard/logout", headers={"Cookie": cookie},
                              allow_redirects=False)
            assert out.status == 302 and out.headers.get("Location") == "/dashboard/login"
            assert "dashboard_session=" in out.headers.get("Set-Cookie", "")
            # After logout the jar is empty, so a forged cookie alone is rejected.
            forged = await c.get("/dashboard",
                                 headers={"Cookie": "dashboard_session=v1.9999999999.deadbeef"})
            assert forged.status == 401
    run(go())


def test_dashboard_login_disabled_without_password():
    from aiohttp.test_utils import TestClient
    app = build_app(_web_store(), dashboard_password=None, worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/dashboard/login")).status == 503
            assert (await c.post("/dashboard/login", data={"password": "x"})).status == 503
    run(go())


def test_download_file_via_getfile_and_size_cap():
    content = "\n".join(f"socks5://10.0.{i // 256}.{i % 256}:1080" for i in range(350))

    async def handler(request):
        if request.path.endswith("/getFile"):
            return web.json_response({"ok": True, "result": {"file_path": "documents/proxies.txt",
                                                             "file_size": len(content)}})
        if "/file/bot" in request.path:
            return web.Response(text=content)
        return web.json_response({"ok": False, "description": "nope"}, status=404)

    async def go():
        server = await _server(handler)
        try:
            base = str(server.make_url("")).rstrip("/")
            async with TelegramClient(TOKEN, api_base=base) as tg:
                blob = await tg.download_file("fid-1")
                assert blob.decode().splitlines() == content.splitlines()
                with pytest.raises(TelegramError):
                    await tg.download_file("fid-1", max_bytes=10)
        finally:
            await server.close()
    run(go())
