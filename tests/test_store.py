from datetime import timedelta

import mongomock
import pytest

import store as st
from store import Store
from weibo import Post


@pytest.fixture
def s():
    client = mongomock.MongoClient()
    store = Store(client["testdb"])
    store.ensure_indexes()
    return store


def _post(pid="100", text="hello\n🎬 raw  "):
    return Post(post_id=pid, bid="b" + pid, uid="7453780346", created_at="x", text_raw=text, image_urls=[], has_video=False)


def test_feed_ids_are_stable_and_numeric_and_add_is_idempotent(s):
    f1, c1 = s.add_feed("7453780346", 42)
    f2, c2 = s.add_feed("7453780346", 42)
    f3, c3 = s.add_feed("1234567890", 42)
    assert c1 and not c2 and c3
    assert f1["feed_id"] == f2["feed_id"] == 1 and f3["feed_id"] == 2
    assert [f["uid"] for f in s.list_feeds()] == ["7453780346", "1234567890"]
    removed = s.remove_feed(1)
    assert removed["uid"] == "7453780346"
    assert s.get_feed(1) is None


def test_enqueue_is_idempotent_and_post_text_is_stored_exactly(s):
    assert s.save_post(_post()) is True
    assert s.save_post(_post()) is False
    assert s.get_post("7453780346", "100")["text_raw"] == "hello\n🎬 raw  "
    assert s.enqueue("7453780346", "100", "text", {}) is True
    assert s.enqueue("7453780346", "100", "text", {}) is False


def test_claim_then_done_is_never_claimed_again(s):
    s.enqueue("u", "1", "text", {})
    job = s.claim_job("w1")
    assert job["status"] == st.RUNNING and job["attempts"] == 1
    assert s.claim_job("w2") is None
    s.update_job(job["_id"], "w1", status=st.DONE)
    assert s.claim_job("w2") is None
    # re-enqueue after done is a no-op: no duplicate upload is ever queued
    assert s.enqueue("u", "1", "text", {}) is False


def test_restart_recovery_resumes_download_stage_and_blocks_uploading(s):
    s.enqueue("u", "1", "video:720p30-avc1", {})
    s.enqueue("u", "2", "video:720p30-avc1", {})
    past = st.utcnow() - timedelta(hours=1)
    s.jobs.update_one({"_id": "u:1:video:720p30-avc1"}, {"$set": {"status": st.RUNNING, "lease_until": past}})
    s.jobs.update_one({"_id": "u:2:video:720p30-avc1"}, {"$set": {"status": st.UPLOADING, "lease_until": past}})
    assert s.recover_stale() == 2
    assert s.get_job("u:1:video:720p30-avc1")["status"] == st.QUEUED
    blocked = s.get_job("u:2:video:720p30-avc1")
    assert blocked["status"] == st.BLOCKED and "may already be in the channel" in blocked["error"]


def test_checkpoint_releases_own_in_flight_jobs_only(s):
    s.enqueue("u", "1", "text", {})
    s.enqueue("u", "2", "text", {})
    s.claim_job("me")
    s.claim_job("other")
    assert s.release_owner("me") == 1
    assert s.get_job("u:1:text")["status"] == st.QUEUED
    assert s.get_job("u:2:text")["status"] == st.RUNNING


def test_redo_without_force_skips_uploaded_and_requeues_failed(s):
    for pid, status in (("1", st.DONE), ("2", st.FAILED), ("3", st.BLOCKED)):
        s.enqueue("u", pid, "text", {})
        s.jobs.update_one({"_id": f"u:{pid}:text"}, {"$set": {"status": status}})
    counts = s.requeue_for_redo("u", force=False)
    assert counts["skipped_done"] == 1 and counts["queued"] == 2
    assert s.get_job("u:1:text")["status"] == st.DONE
    assert s.get_job("u:2:text")["status"] == st.QUEUED


def test_redo_force_explicitly_requeues_done(s):
    s.enqueue("u", "1", "text", {})
    s.jobs.update_one({"_id": "u:1:text"}, {"$set": {"status": st.DONE}})
    s.requeue_for_redo("u", force=True)
    job = s.get_job("u:1:text")
    assert job["status"] == st.QUEUED and job["force"] is True


def test_retry_backoff_and_max_attempts(s):
    s.enqueue("u", "1", "text", {})
    job = s.claim_job("w")
    s.mark_failed(job["_id"], "boom", job["attempts"], owner="w")
    failed = s.get_job("u:1:text")
    assert failed["status"] == st.FAILED and failed["next_attempt_at"] > st.utcnow()
    assert s.claim_job("w") is None  # not due yet
    s.jobs.update_one({"_id": "u:1:text"}, {"$set": {"next_attempt_at": st.utcnow() - timedelta(seconds=1), "attempts": st.MAX_ATTEMPTS}})
    assert s.claim_job("w") is None  # attempts exhausted


def test_stats_and_heartbeat_and_offset_persist(s):
    s.enqueue("u", "1", "text", {})
    s.set_offset(77)
    s.heartbeat("w-1")
    assert s.get_offset() == 77
    assert s.last_heartbeat("w-1") is not None
    assert s.stats()["feeds"] == 0 and s.stats()["jobs"]["queued"] == 1
