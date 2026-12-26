"""MongoDB state layer.

Idempotency: every job has a deterministic _id ``<uid>:<post_id>:<kind-or-rendition>``, so inserting
the same work twice is a no-op. A job whose status is ``done`` has been uploaded to the channel and is
never re-queued unless the owner explicitly passes ``--force``.

Leases: a claimed job carries ``lease_owner``/``lease_until``. Expired leases are recovered on startup
and whenever a worker claims work, so interrupted jobs resume exactly once.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

MAX_ATTEMPTS = 5
LEASE_SECONDS = 900

# job statuses
QUEUED, RUNNING, DOWNLOADED, UPLOADING, DONE, FAILED, BLOCKED = (
    "queued", "running", "downloaded", "uploading", "done", "failed", "blocked")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def job_id(uid: str, post_id: str, kind: str) -> str:
    return f"{uid}:{post_id}:{kind}"


class Store:
    def __init__(self, db: Any):
        self.db = db
        self.feeds = db["feeds"]
        self.posts = db["posts"]
        self.jobs = db["jobs"]
        self.proxies = db["proxies"]
        self.state = db["state"]
        self.counters = db["counters"]

    # ------------------------------------------------------------- setup
    def ensure_indexes(self) -> None:
        self.feeds.create_index([("uid", ASCENDING)], unique=True)
        self.feeds.create_index([("feed_id", ASCENDING)], unique=True)
        self.posts.create_index([("uid", ASCENDING), ("post_id", ASCENDING)], unique=True)
        self.jobs.create_index([("status", ASCENDING), ("next_attempt_at", ASCENDING)])
        self.jobs.create_index([("uid", ASCENDING), ("post_id", ASCENDING)])
        self.jobs.create_index([("status", ASCENDING), ("uploaded_at", DESCENDING)])
        self.jobs.create_index([("tg_message_id", ASCENDING)], sparse=True)
        self.proxies.create_index([("url", ASCENDING)], unique=True)

    # ------------------------------------------------------------- feeds
    def _next_feed_id(self) -> int:
        doc = self.counters.find_one_and_update(
            {"_id": "feed_id"}, {"$inc": {"seq": 1}}, upsert=True, return_document=ReturnDocument.AFTER)
        return int(doc["seq"])

    def add_feed(self, uid: str, added_by: int) -> tuple[dict[str, Any], bool]:
        """Return (feed, created). Adding an existing UID is a no-op."""
        existing = self.feeds.find_one({"uid": uid})
        if existing:
            return existing, False
        doc = {"uid": uid, "feed_id": self._next_feed_id(), "added_by": added_by,
               "created_at": utcnow(), "enabled": True, "last_post_id": None, "last_checked_at": None,
               "latest_post_at": None, "screen_name": ""}
        try:
            self.feeds.insert_one(doc)
        except DuplicateKeyError:
            return self.feeds.find_one({"uid": uid}), False
        return doc, True

    def remove_feed(self, feed_id: int) -> dict[str, Any] | None:
        return self.feeds.find_one_and_delete({"feed_id": feed_id})

    def list_feeds(self) -> list[dict[str, Any]]:
        return list(self.feeds.find({}, sort=[("feed_id", ASCENDING)]))

    def get_feed(self, feed_id: int) -> dict[str, Any] | None:
        return self.feeds.find_one({"feed_id": feed_id})

    def feed_by_uid(self, uid: str) -> dict[str, Any] | None:
        return self.feeds.find_one({"uid": str(uid)})

    def update_feed(self, uid: str, **fields: Any) -> None:
        self.feeds.update_one({"uid": uid}, {"$set": fields})

    # ------------------------------------------------------------- posts & jobs
    def save_post(self, post: Any) -> bool:
        """Persist a post's text and media list. Returns True if the post is new.

        On a duplicate (e.g. /redo re-listing history), refresh the stored text/media from the
        fresh parse so format fixes apply to already-known posts too; returns False.
        """
        doc = {"uid": post.uid, "post_id": post.post_id, "bid": post.bid, "created_at_weibo": post.created_at,
               "screen_name": getattr(post, "screen_name", "") or "",
               "text_raw": post.text_raw, "text_parse_mode": getattr(post, "text_parse_mode", None),
               "image_urls": list(post.image_urls), "kind": post.kind,
               "url": post.url, "seen_at": utcnow()}
        try:
            self.posts.insert_one(doc)
            return True
        except DuplicateKeyError:
            # Already known: refresh stored fields that changed (format fixes then apply to
            # already-seen posts on /redo). Best-effort — the post exists either way.
            try:
                existing = self.posts.find_one({"uid": post.uid, "post_id": post.post_id}) or {}
                refresh = {k: v for k, v in doc.items()
                           if k not in ("uid", "post_id", "_id") and existing.get(k) != v}
                if refresh:
                    self.posts.update_one({"uid": post.uid, "post_id": post.post_id}, {"$set": refresh})
            except DuplicateKeyError:
                pass
            return False

    def get_post(self, uid: str, post_id: str) -> dict[str, Any] | None:
        return self.posts.find_one({"uid": uid, "post_id": post_id})

    def enqueue(self, uid: str, post_id: str, kind: str, payload: dict[str, Any]) -> bool:
        """Create a queued job once. Returns True only when a new job was inserted."""
        now = utcnow()
        doc = {"_id": job_id(uid, post_id, kind), "uid": uid, "post_id": post_id, "kind": kind,
               "status": QUEUED, "attempts": 0, "error": None, "next_attempt_at": now,
               "lease_owner": None, "lease_until": None, "created_at": now, "updated_at": now}
        doc.update(payload)
        try:
            self.jobs.insert_one(doc)
            return True
        except DuplicateKeyError:
            return False

    def claim_job(self, owner: str, now: datetime | None = None) -> dict[str, Any] | None:
        """Atomically claim one runnable job (queued, due retry, or expired lease)."""
        now = now or utcnow()
        query = {"$or": [
            {"status": QUEUED},
            {"status": FAILED, "next_attempt_at": {"$lte": now}, "attempts": {"$lt": MAX_ATTEMPTS}},
            {"status": {"$in": [RUNNING, DOWNLOADED, UPLOADING]}, "lease_until": {"$lt": now}},
        ]}
        return self.jobs.find_one_and_update(
            query,
            {"$set": {"status": RUNNING, "lease_owner": owner, "lease_until": now + timedelta(seconds=LEASE_SECONDS),
                      "updated_at": now},
             "$inc": {"attempts": 1}},
            sort=[("created_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    def update_job(self, jid: str, owner: str | None = None, **fields: Any) -> None:
        fields["updated_at"] = utcnow()
        query: dict[str, Any] = {"_id": jid}
        if owner is not None:
            query["lease_owner"] = owner
        self.jobs.update_one(query, {"$set": fields})

    def renew_lease(self, jid: str, owner: str) -> None:
        now = utcnow()
        self.jobs.update_one({"_id": jid, "lease_owner": owner},
                             {"$set": {"lease_until": now + timedelta(seconds=LEASE_SECONDS), "updated_at": now}})

    def mark_failed(self, jid: str, error: str, attempts: int, owner: str | None = None) -> None:
        backoff = min(3600, 30 * (2 ** max(0, attempts - 1)))
        self.update_job(jid, owner, status=FAILED, error=error[:500], lease_owner=None, lease_until=None,
                        next_attempt_at=utcnow() + timedelta(seconds=backoff))

    def mark_blocked(self, jid: str, reason: str, owner: str | None = None) -> None:
        """Large files that cannot be uploaded by the configured path are recorded, never skipped."""
        self.update_job(jid, owner, status=BLOCKED, error=reason[:500], lease_owner=None, lease_until=None)

    def release_owner(self, owner: str) -> int:
        """Checkpoint: return this worker's in-flight jobs to the queue (used by /restart and shutdown)."""
        res = self.jobs.update_many({"lease_owner": owner, "status": {"$in": [RUNNING, DOWNLOADED]}},
                                    {"$set": {"status": QUEUED, "lease_owner": None, "lease_until": None,
                                              "updated_at": utcnow()}})
        return int(res.modified_count)

    def recover_stale(self, now: datetime | None = None) -> int:
        """On startup: expired leases are recovered.

        Download-stage jobs go back to the queue (resumable from GridFS or re-downloaded).
        A job interrupted while uploading may already exist in the channel, so it is parked as
        ``blocked`` for an explicit owner decision instead of being re-sent automatically.
        """
        now = now or utcnow()
        lease = {"lease_until": {"$lt": now}}
        res = self.jobs.update_many(
            {"status": {"$in": [RUNNING, DOWNLOADED]}, **lease},
            {"$set": {"status": QUEUED, "lease_owner": None, "lease_until": None, "updated_at": now}})
        blocked = self.jobs.update_many(
            {"status": UPLOADING, **lease},
            {"$set": {"status": BLOCKED, "lease_owner": None, "lease_until": None, "updated_at": now,
                      "error": "interrupted during upload; it may already be in the channel. "
                               "Check the channel, then /redo <feed> --force to re-send."}})
        return int(res.modified_count) + int(blocked.modified_count)

    def requeue_for_redo(self, uid: str, force: bool, videos_only: bool = False) -> dict[str, int]:
        """Rebuild the queue for one feed. Without force, done jobs are never touched (no duplicate uploads).

        videos_only: force semantics restricted to resolve/video jobs (text/images untouched).
        """
        counts = {"queued": 0, "skipped_done": 0}
        base = {"uid": uid}
        counts["skipped_done"] = self.jobs.count_documents({**base, "status": DONE})
        video_filter = {"$or": [{"kind": "resolve"}, {"kind": {"$regex": "^video:"}}]} if videos_only else {}
        if force or videos_only:
            query = {**base, **video_filter, "status": {"$in": [DONE, FAILED, BLOCKED, QUEUED]}}
            res = self.jobs.update_many(query,
                                        {"$set": {"status": QUEUED, "attempts": 0, "error": None,
                                                  "next_attempt_at": utcnow(), "force": True}})
        else:
            res = self.jobs.update_many({**base, "status": {"$in": [FAILED, BLOCKED]}},
                                        {"$set": {"status": QUEUED, "attempts": 0, "error": None,
                                                  "next_attempt_at": utcnow()}})
        counts["queued"] = int(res.modified_count)
        return counts

    def job_status_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.jobs.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
            out[str(row["_id"])] = int(row["n"])
        return out

    def get_job(self, jid: str) -> dict[str, Any] | None:
        return self.jobs.find_one({"_id": jid})

    def jobs_by_post_id(self, post_id: str) -> list[dict[str, Any]]:
        return list(self.jobs.find({"post_id": str(post_id)}, sort=[("kind", ASCENDING)]))

    def jobs_for_post(self, uid: str, post_id: str) -> list[dict[str, Any]]:
        return list(self.jobs.find({"uid": uid, "post_id": post_id}, sort=[("kind", ASCENDING)]))

    def recent_jobs(self, limit: int = 20, statuses: Iterable[str] | None = None) -> list[dict[str, Any]]:
        q = {"status": {"$in": list(statuses)}} if statuses else {}
        return list(self.jobs.find(q, sort=[("updated_at", DESCENDING)], limit=limit))

    def recent_uploads(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(self.jobs.find({"status": DONE}, sort=[("uploaded_at", DESCENDING)], limit=limit))

    def stats(self) -> dict[str, Any]:
        jobs = self.job_status_counts()
        agg = list(self.jobs.aggregate([
            {"$match": {"status": DONE}},
            {"$group": {"_id": "$kind", "n": {"$sum": 1}, "bytes": {"$sum": {"$ifNull": ["$size_bytes", 0]}}}},
        ]))
        uploads = {str(r["_id"]): {"count": int(r["n"]), "bytes": int(r["bytes"])} for r in agg}
        return {"feeds": self.feeds.count_documents({}), "posts": self.posts.count_documents({}),
                "jobs": jobs, "uploads": uploads,
                "failed": jobs.get(FAILED, 0), "blocked": jobs.get(BLOCKED, 0)}

    # ------------------------------------------------------------- proxies
    def add_proxy(self, url: str, source: str = "telegram") -> bool:
        """Save one proxy URL (durable in MongoDB, survives redeploys). True if newly added."""
        try:
            self.proxies.insert_one({"url": url, "added_at": utcnow(), "source": source})
            return True
        except DuplicateKeyError:
            return False

    def add_proxies(self, urls: list[str], source: str = "dashboard") -> tuple[int, int]:
        """Save many proxies; returns (added, already_present).

        Bulk path: dedupe in-process, drop already-saved URLs with one query,
        then a single insert_many — thousands of lines stay fast (the old
        one-insert-per-proxy loop could time out on big .txt uploads).
        """
        unique = list(dict.fromkeys(urls))
        if not unique:
            return 0, 0
        existing = {d["url"] for d in self.proxies.find({}, {"url": 1})}
        fresh = [u for u in unique if u not in existing]
        added = 0
        if fresh:
            docs = [{"url": u, "added_at": utcnow(), "source": source} for u in fresh]
            try:
                self.proxies.insert_many(docs, ordered=False)
                added = len(fresh)
            except DuplicateKeyError:  # concurrent writer raced us: exact per-item accounting
                added = sum(1 for u in fresh if self.add_proxy(u, source=source))
        return added, len(urls) - added

    def list_proxy_docs(self) -> list[dict[str, Any]]:
        return list(self.proxies.find({}, sort=[("added_at", ASCENDING), ("url", ASCENDING)]))

    def list_proxies(self) -> list[str]:
        return [d["url"] for d in self.list_proxy_docs()]

    def remove_proxy(self, url: str) -> bool:
        return int(self.proxies.delete_one({"url": url}).deleted_count) > 0

    def proxy_count(self) -> int:
        return int(self.proxies.count_documents({}))

    # ------------------------------------------------------------- state
    def get_offset(self) -> int:
        doc = self.state.find_one({"_id": "telegram_offset"})
        return int(doc["value"]) if doc else 0

    def set_offset(self, value: int) -> None:
        self.state.update_one({"_id": "telegram_offset"}, {"$set": {"value": int(value)}}, upsert=True)

    def get_setting(self, key: str, default: str = "") -> str:
        """Small persisted key/value settings (e.g. the /tra translation language)."""
        doc = self.state.find_one({"_id": f"setting:{key}"})
        return str(doc["value"]) if doc and doc.get("value") is not None else default

    def set_setting(self, key: str, value: str) -> None:
        self.state.update_one({"_id": f"setting:{key}"}, {"$set": {"value": str(value)}}, upsert=True)

    def heartbeat(self, worker: str) -> None:
        self.state.update_one({"_id": f"heartbeat:{worker}"}, {"$set": {"at": utcnow()}}, upsert=True)

    def last_heartbeat(self, worker: str) -> datetime | None:
        doc = self.state.find_one({"_id": f"heartbeat:{worker}"})
        return doc["at"] if doc else None

    def cancel_pending(self, uid: str) -> int:
        """Remove queued/failed work for a feed being removed. Done records stay for de-duplication."""
        res = self.jobs.delete_many({"uid": uid, "status": {"$in": [QUEUED, FAILED, BLOCKED]}})
        return int(res.deleted_count)
