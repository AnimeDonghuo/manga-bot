"""Proxy management via Telegram + dashboard, and MongoDB-backed saved proxies.

Sync style (asyncio.run) like the other offline tests: no pytest-asyncio needed.
"""
import asyncio
import base64

import mongomock
import pytest
from aiohttp.test_utils import TestClient, TestServer

import bot as bot_mod
import proxy_pool as pp
from bot import CommandRouter, Context
from proxy_pool import ProxySelector
from store import Store
from web import build_app

OWNER = 1001
PROXY1 = "socks5://alice:hunter2@10.0.0.1:1080"
PROXY2 = "http://10.0.0.2:8080"


def run(coro):
    return asyncio.run(coro)


def make_store():
    s = Store(mongomock.MongoClient()["proxyfeat"])
    s.ensure_indexes()
    return s


def msg(text, user=OWNER):
    return {"text": text, "from": {"id": user}, "chat": {"id": user}}


# ---------------------------------------------------------------- store/selector
def test_store_proxies_add_list_remove_idempotent():
    s = make_store()
    assert s.add_proxy(PROXY1, source="telegram") is True
    assert s.add_proxy(PROXY1, source="telegram") is False       # duplicate is a no-op
    assert s.add_proxies([PROXY2, PROXY1], source="dashboard") == (1, 1)
    assert sorted(s.list_proxies()) == sorted([PROXY1, PROXY2])
    assert s.proxy_count() == 2
    by_url = {d["url"]: d for d in s.list_proxy_docs()}
    assert by_url[PROXY1]["source"] == "telegram" and by_url[PROXY2]["source"] == "dashboard"
    assert s.remove_proxy(PROXY1) is True
    assert s.remove_proxy(PROXY1) is False
    assert s.list_proxies() == [PROXY2]


def test_selector_includes_saved_proxies_deduped_after_direct(tmp_path):
    pool = tmp_path / "pool.json"
    pp.save_pool(str(pool), [{"url": PROXY2}])
    saved = [PROXY1, PROXY2]  # PROXY2 duplicates the file pool
    sel = ProxySelector(str(pool), extra=lambda: saved)
    assert sel.candidates() == [None, PROXY2, PROXY1]             # direct, file, then saved


def test_selector_survives_broken_pool_and_failing_extra(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("not json{")
    sel = ProxySelector(str(broken), extra=lambda: (_ for _ in ()).throw(RuntimeError("mongo down")))
    assert sel.candidates() == [None]


# ---------------------------------------------------------------- telegram bot
class FakeTg:
    def __init__(self):
        self.sent = []

    async def send_text(self, chat_id, text):
        self.sent.append((chat_id, text))
        return {"message_id": 1}


def make_router(store=None, tg=None, **ctx_kw):
    store = store or make_store()
    router = CommandRouter(Context(store=store, tg=tg, supervisor=None, owner_user_id=OWNER, **ctx_kw))
    return router, store


def test_help_lists_proxy_commands():
    router, _ = make_router()

    async def go():
        return await router.handle_message(msg("/help"))
    text = run(go())
    for cmd in ("/proxy", "/addproxy", "/delproxy", "/checkproxy"):
        assert cmd in text


def test_addproxy_list_delproxy_flow_masks_passwords():
    router, store = make_router()

    async def go():
        out = await router.handle_message(msg(f"/addproxy {PROXY1} bad-url {PROXY2}"))
        assert "added:" in out and "invalid" in out and "hunter2" not in out
        out2 = await router.handle_message(msg(f"/addproxy {PROXY1}"))
        assert "already saved" in out2
        listing = await router.handle_message(msg("/proxy"))
        assert "hunter2" not in listing and "10.0.0.1" in listing and "10.0.0.2:8080" in listing
        removed = await router.handle_message(msg(f"/delproxy {PROXY1}"))
        assert "removed:" in removed and "hunter2" not in removed
        missing = await router.handle_message(msg("/delproxy socks5://10.9.9.9:1080"))
        assert "No such saved proxy" in missing
    run(go())
    assert store.list_proxies() == [PROXY2]


def test_proxy_commands_denied_for_non_owner_without_side_effects():
    router, store = make_router()

    async def go():
        for text in ("/proxy", f"/addproxy {PROXY1}", f"/delproxy {PROXY1}", f"/checkproxy {PROXY1}"):
            assert await router.handle_message(msg(text, user=999)) is None
    run(go())
    assert store.list_proxies() == []


def test_checkproxy_runs_in_background_and_reports_and_saves(monkeypatch):
    seen = {}

    async def fake_check(proxy, test_uid, cookie=None):
        seen.update(proxy=proxy, uid=test_uid, cookie=cookie)
        return pp.CheckResult(proxy, True, "all")

    monkeypatch.setattr(bot_mod, "check_proxy", fake_check)
    tg = FakeTg()
    router, store = make_router(tg=tg, weibo_cookie="SUB=_2A25test; SUBP=x")

    async def go():
        reply = await router.handle_message(msg(f"/checkproxy {PROXY1}"))
        assert "background" in reply and "hunter2" not in reply
        assert tg.sent == []                                     # not finished yet
        for task in list(router._bg):
            await task
    run(go())
    assert seen == {"proxy": PROXY1, "uid": "7453780346", "cookie": "SUB=_2A25test; SUBP=x"}
    assert store.list_proxies() == [PROXY1]                      # passing check saves it
    assert len(tg.sent) == 1 and "hunter2" not in tg.sent[0][1] and "Saved" in tg.sent[0][1]


def test_checkproxy_failure_reported_not_saved(monkeypatch):
    async def fake_check(proxy, test_uid, cookie=None):
        return pp.CheckResult(proxy, False, "latest_post_api", "ok=-100")

    monkeypatch.setattr(bot_mod, "check_proxy", fake_check)
    tg = FakeTg()
    router, store = make_router(tg=tg)

    async def go():
        await router.handle_message(msg(f"/checkproxy {PROXY1}"))
        for task in list(router._bg):
            await task
    run(go())
    assert store.list_proxies() == []
    assert "FAIL" in tg.sent[0][1]


# ---------------------------------------------------------------- dashboard web
def auth_headers(pwd="pw-123456"):
    return {"Authorization": "Basic " + base64.b64encode(f"owner:{pwd}".encode()).decode()}


def test_dashboard_proxy_api_and_ui():
    store = make_store()
    app = build_app(store, dashboard_password="pw-123456", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            # everything is owner-only
            assert (await c.get("/dashboard/proxies")).status == 401
            assert (await c.post("/dashboard/proxies", json={"text": PROXY1})).status == 401
            assert (await c.delete("/dashboard/proxies", params={"url": PROXY1})).status == 401
            # dashboard UI has the proxies section with upload controls
            page = await c.get("/dashboard", headers=auth_headers())
            assert page.status == 200
            body = await page.text()
            assert "Proxies" in body and 'id="proxyFile"' in body and 'id="proxyText"' in body
            assert "addProxies" in body
            # add via JSON text (what the UI sends, incl. file-picker content)
            r = await c.post("/dashboard/proxies", headers=auth_headers(),
                             json={"text": f"{PROXY1}\n# comment\nbad\n{PROXY2}\n"})
            assert r.status == 200
            data = await r.json()
            assert data["added"] == 2 and data["skipped"] == 0 and len(data["invalid"]) == 1
            assert "hunter2" not in str(data)                    # credentials never returned
            # re-adding is idempotent
            r = await c.post("/dashboard/proxies", headers=auth_headers(), json={"url": PROXY1})
            assert (await r.json())["added"] == 0
            # form-encoded add (no-JS fallback path)
            r = await c.post("/dashboard/proxies", headers=auth_headers(),
                             data={"proxies": "socks5://10.0.0.3:1080"})
            assert (await r.json())["added"] == 1
            # list (masked)
            r = await c.get("/dashboard/proxies", headers=auth_headers())
            data = await r.json()
            assert data["count"] == 3 and "hunter2" not in str(data)
            masked = [p for p in data["proxies"] if "10.0.0.1" in p][0]
            # delete by masked form (what the UI buttons send)
            r = await c.delete("/dashboard/proxies", headers=auth_headers(), params={"url": masked})
            assert r.status == 200
            assert sorted(store.list_proxies()) == sorted([PROXY2, "socks5://10.0.0.3:1080"])
            # delete unknown -> 404
            r = await c.delete("/dashboard/proxies", headers=auth_headers(),
                               params={"url": "socks5://9.9.9.9:1080"})
            assert r.status == 404
    run(go())


def test_dashboard_proxy_file_upload_multipart():
    store = make_store()
    app = build_app(store, dashboard_password="pw-123456", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            form = {"file": (b"socks5://10.0.0.5:1080\nsocks5://10.0.0.6:1080\n", "proxies.txt")}
            r = await c.post("/dashboard/proxies", headers=auth_headers(), data=form)
            assert r.status == 200, await r.text()
            data = await r.json()
            assert data["added"] == 2
    run(go())
    assert store.list_proxies() == ["socks5://10.0.0.5:1080", "socks5://10.0.0.6:1080"]


def test_dashboard_proxies_disabled_without_password():
    app = build_app(make_store(), dashboard_password=None, worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            assert (await c.get("/dashboard/proxies")).status == 503
            assert (await c.post("/dashboard/proxies", json={"text": PROXY1})).status == 503
    run(go())


# ---------------------------------------------------------------- bulk .txt uploads

def _gen_proxies(n, start=0):
    return [f"socks5://10.0.{(start + i) // 256}.{(start + i) % 256}:1080" for i in range(n)]


def test_bot_accepts_txt_document_with_350_proxies():
    store = make_store()
    txt = "\n".join(_gen_proxies(350) + ["bad-line", "# comment", ""])

    class FakeTg:
        async def download_file(self, file_id, max_bytes=2 * 1024 * 1024):
            assert file_id == "fid1"
            return txt.encode()

    router = CommandRouter(Context(store=store, tg=FakeTg(), supervisor=None, owner_user_id=OWNER))
    message = {"from": {"id": OWNER}, "chat": {"id": OWNER},
               "document": {"file_id": "fid1", "file_name": "proxies.txt",
                            "mime_type": "text/plain", "file_size": len(txt)}}
    out = run(router.handle_message(message))
    assert "351 proxy lines" in out and "Saved 350 new" in out and "invalid 1" in out
    assert store.proxy_count() == 350
    # Non-owner documents are ignored entirely (no download, no save, no reply).
    assert run(router.handle_message({**message, "from": {"id": 999}})) is None
    assert store.proxy_count() == 350


def test_addproxy_reports_truncation_instead_of_silent():
    store = make_store()
    router = CommandRouter(Context(store=store, tg=None, supervisor=None, owner_user_id=OWNER))
    out = run(router.handle_message(msg("/addproxy " + " ".join(_gen_proxies(101)))))
    assert "Only the first 100" in out and "ignored" in out
    assert store.proxy_count() == 100


def test_dashboard_accepts_large_txt_and_reports_counts(monkeypatch):
    import web as web_mod

    store = make_store()
    app = build_app(store, dashboard_password="pw-123456", worker_ids=lambda: [])

    async def go():
        async with TestClient(TestServer(app)) as c:
            page = await c.get("/dashboard", headers=auth_headers())
            body = await page.text()
            assert 'id="addProxyBtn"' in body and "Uploading" in body  # progress + feedback UI
            text = "\n".join(_gen_proxies(600) + ["bad", "# comment"])
            r = await c.post("/dashboard/proxies", headers=auth_headers(), json={"text": text})
            assert r.status == 200
            data = await r.json()
            assert data["added"] == 600 and data["received"] == 601
            assert data["invalid_count"] == 1 and data["truncated"] == 0 and data["count"] == 600
            # Over-limit uploads are processed up to the cap and *reported*, never silent.
            monkeypatch.setattr(web_mod, "PROXY_LINE_LIMIT", 5)
            r2 = await c.post("/dashboard/proxies", headers=auth_headers(),
                              json={"text": "\n".join(_gen_proxies(8, start=1000))})
            data2 = await r2.json()
            assert r2.status == 200 and data2["received"] == 8
            assert data2["processed"] == 5 and data2["truncated"] == 3 and data2["added"] == 5
    run(go())
    assert store.proxy_count() == 605
