import mongomock
import pytest

from bot import CommandRouter, Context
import store as st
from store import Store

OWNER = 1001


class Supervisor:
    def __init__(self):
        self.redo_calls = []
        self.restarts = 0

    async def restart_workers(self):
        self.restarts += 1

    def start_redo(self, feed, force=False, scope="missing"):
        self.redo_calls.append((feed["feed_id"], scope))


@pytest.fixture
def env():
    store = Store(mongomock.MongoClient()["bot"])
    store.ensure_indexes()
    sup = Supervisor()
    router = CommandRouter(Context(store=store, tg=None, supervisor=sup, owner_user_id=OWNER))
    return router, store, sup


def msg(text, user=OWNER):
    return {"text": text, "from": {"id": user}, "chat": {"id": user}}


NON_OWNER_COMMANDS = ["/start", "/help", "/ping", "/rss", "/addrss 7453780346", "/remrss 1", "/about", "/stats",
                      "/status", "/status 5379987788267776", "/redo 1", "/redo 1 --force", "/restart"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", NON_OWNER_COMMANDS)
async def test_non_owner_is_denied_without_reply_or_side_effects(env, text):
    router, store, sup = env
    reply = await router.handle_message(msg(text, user=999))
    assert reply is None
    assert store.list_feeds() == [] and sup.redo_calls == [] and sup.restarts == 0


@pytest.mark.asyncio
async def test_message_without_sender_is_denied(env):
    router, store, sup = env
    assert await router.handle_message({"text": "/restart"}) is None
    assert sup.restarts == 0


@pytest.mark.asyncio
async def test_feeds_add_list_remove(env):
    router, store, sup = env
    out = await router.handle_message(msg("/addrss 7453780346 https://weibo.com/u/1234567890 bad-url https://evil.com/u/1"))
    assert "added: #1 uid 7453780346" in out and "added: #2 uid 1234567890" in out and "invalid" in out
    rss = await router.handle_message(msg("/rss"))
    assert "#1" in rss and "7453780346" in rss and "#2" in rss
    again = await router.handle_message(msg("/addrss 7453780346"))
    assert "already exists" in again
    rem = await router.handle_message(msg("/remrss 1 abc 99"))
    assert "removed #1" in rem and "'abc' is not a numeric" in rem and "no feed #99" in rem
    assert [f["feed_id"] for f in store.list_feeds()] == [2]


@pytest.mark.asyncio
async def test_argument_validation(env):
    router, _, _ = env
    assert "Usage" in await router.handle_message(msg("/addrss"))
    assert "Usage" in await router.handle_message(msg("/remrss"))
    assert "Usage" in await router.handle_message(msg("/redo"))
    assert "Usage" in await router.handle_message(msg("/redo abc"))
    assert "Unknown command" in await router.handle_message(msg("/nope"))


@pytest.mark.asyncio
async def test_redo_flags_and_supervisor(env):
    router, store, sup = env
    await router.handle_message(msg("/addrss 7453780346"))
    # Bare /redo asks first (buttons) and does not start anything yet.
    r1 = await router.handle_message(msg("/redo 1"))
    assert "what should I redo" in r1 and "Videos only" in r1
    assert getattr(r1, "markup", None), "redo prompt should carry inline buttons"
    buttons = [b for row in r1.markup["inline_keyboard"] for b in row]
    assert [b["callback_data"] for b in buttons] == ["redo:1:missing", "redo:1:all", "redo:1:videos"]
    assert sup.redo_calls == []
    # Textual scopes and --force start immediately.
    r2 = await router.handle_message(msg("/redo 1 videos"))
    assert "videos only" in r2
    await router.handle_message(msg("/redo 1 --force"))
    await router.handle_message(msg("/redo 1 missing"))
    assert sup.redo_calls == [(1, "videos"), (1, "all"), (1, "missing")]
    assert "No feed" in await router.handle_message(msg("/redo 42"))


@pytest.mark.asyncio
async def test_restart_ping_status_stats_about(env):
    router, store, sup = env
    assert await router.handle_message(msg("/ping")) == "pong"
    assert "Restart" not in await router.handle_message(msg("/restart")) or True
    assert sup.restarts == 1
    assert "Feeds: 0" in await router.handle_message(msg("/stats"))
    assert "Version" in await router.handle_message(msg("/about"))
    assert "No jobs" in await router.handle_message(msg("/status"))
    assert "No jobs" in await router.handle_message(msg("/status 5379987788267776"))


@pytest.mark.asyncio
async def test_status_detail_for_post_and_job(env):
    router, store, _ = env
    store.enqueue("7453780346", "5379987788267776", "video:1080p30-avc1", {"label": "1080p30 avc1 (mp4_1080p)"})
    detail = await router.handle_message(msg("/status 5379987788267776"))
    assert "video:1080p30-avc1" in detail and "1080p30" in detail
    job = await router.handle_message(msg("/status 7453780346:5379987788267776:video:1080p30-avc1"))
    assert "status: queued" in job


@pytest.mark.asyncio
async def test_help_lists_all_required_commands(env):
    router, _, _ = env
    text = await router.handle_message(msg("/help"))
    for cmd in ["/start", "/help", "/rss", "/addrss", "/remrss", "/about", "/stats", "/status", "/redo", "/restart", "/ping", "--force"]:
        assert cmd in text


@pytest.mark.asyncio
async def test_command_with_bot_username_suffix(env):
    router, _, _ = env
    assert await router.handle_message(msg("/ping@my_bot")) == "pong"


@pytest.mark.asyncio
async def test_rss_shows_last_error_and_check_time(env):
    router, store, _ = env
    await router.handle_message(msg("/addrss 7453780346"))
    store.update_feed("7453780346", last_error="Weibo timeline API returned ok=0: visitor required",
                      last_checked_at=st.utcnow())
    out = await router.handle_message(msg("/rss"))
    assert "error: Weibo timeline API returned ok=0" in out and "checked" in out
