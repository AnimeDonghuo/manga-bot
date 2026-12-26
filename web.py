"""HTTP surface: /healthz (liveness), /readyz (Mongo + worker readiness), owner-only /dashboard."""
from __future__ import annotations

import asyncio
import base64
import hmac
import html
from datetime import timedelta
from typing import Any, Callable

from aiohttp import web

from redact import redact
from store import utcnow

HEARTBEAT_MAX_AGE = timedelta(seconds=120)
DASHBOARD_USER = "owner"


def _check_basic(request: web.Request, password: str) -> bool:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        user, _, pwd = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(user, DASHBOARD_USER) and hmac.compare_digest(pwd, password)


def build_app(store: Any, dashboard_password: str | None, worker_ids: Callable[[], list[str]]) -> web.Application:
    app = web.Application()

    async def healthz(_r: web.Request) -> web.Response:
        # Liveness only: the web process is up and serving.
        return web.json_response({"status": "ok"})

    async def readyz(_r: web.Request) -> web.Response:
        checks: dict[str, str] = {}
        try:
            await asyncio.wait_for(asyncio.to_thread(store.db.client.admin.command, "ping"), timeout=5)
            checks["mongodb"] = "ok"
        except Exception:  # noqa: BLE001 - no URI or credentials in the response
            checks["mongodb"] = "unavailable"
        now = utcnow()
        alive = []
        for wid in worker_ids():
            hb = store.last_heartbeat(wid)
            alive.append(bool(hb and now - hb < HEARTBEAT_MAX_AGE))
        checks["worker"] = "ok" if alive and all(alive) else "stale"
        ready = checks["mongodb"] == "ok" and checks["worker"] == "ok"
        return web.json_response({"ready": ready, "checks": checks}, status=200 if ready else 503)

    async def dashboard(request: web.Request) -> web.Response:
        if not dashboard_password:
            return web.Response(status=503, text="Dashboard disabled: set DASHBOARD_PASSWORD.")
        if not _check_basic(request, dashboard_password):
            return web.Response(status=401, text="Authentication required", headers={"WWW-Authenticate": 'Basic realm="owner"'})
        return web.Response(text=render_dashboard(store), content_type="text/html")

    async def root(request: web.Request) -> web.Response:
        # Unauthenticated "/" answers 200 so HTTP health probes that hit the root pass.
        # It reveals no data; with valid owner credentials it serves the dashboard.
        if dashboard_password and _check_basic(request, dashboard_password):
            return await dashboard(request)
        return web.json_response({"status": "ok", "dashboard": "owner login required"})

    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", readyz)
    app.router.add_get("/", root)
    app.router.add_get("/dashboard", dashboard)
    return app


def _e(value: Any) -> str:
    return html.escape(redact(value if value is not None else "-"))


def render_dashboard(store: Any) -> str:
    s = store.stats()
    feeds = store.list_feeds()
    queued = store.recent_jobs(limit=25, statuses=["queued", "running", "downloaded", "uploading"])
    uploads = store.recent_uploads(limit=25)
    errors = store.recent_jobs(limit=25, statuses=["failed", "blocked"])
    rows = lambda items, cols: "".join("<tr>" + "".join(f"<td>{c}</td>" for c in cols(i)) + "</tr>" for i in items)
    feed_rows = rows(feeds, lambda f: [_e(f["feed_id"]), _e(f["uid"]), _e(f.get("last_post_id")), _e(f.get("last_checked_at")), _e(f.get("last_error"))])
    queue_rows = rows(queued, lambda j: [_e(j["_id"]), _e(j["status"]), _e(j.get("attempts")), _e(j.get("label"))])
    upload_rows = rows(uploads, lambda j: [_e(j["_id"]), _e(j.get("label")), _e(j.get("size_bytes")), _e(j.get("tg_message_id")), _e(j.get("uploaded_at"))])
    error_rows = rows(errors, lambda j: [_e(j["_id"]), _e(j["status"]), _e(j.get("error"))])
    up = "".join(f"<li>{_e(k)}: {_e(v['count'])} files, {v['bytes'] / 1048576:.1f} MB</li>" for k, v in s["uploads"].items())
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Weibo → Telegram dashboard</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;background:#fafafa;color:#222}}
table{{border-collapse:collapse;width:100%;margin-bottom:24px;background:#fff}}
td,th{{border:1px solid #ddd;padding:6px 8px;font-size:13px;text-align:left;word-break:break-all}}
h2{{margin-top:28px}}</style></head><body>
<h1>Weibo → Telegram</h1>
<p>Feeds: <b>{_e(s['feeds'])}</b> · Posts: <b>{_e(s['posts'])}</b> · Failed: <b>{_e(s['failed'])}</b> · Blocked: <b>{_e(s['blocked'])}</b></p>
<p>Jobs by status: {_e(s['jobs'])}</p>
<h2>Uploads</h2><ul>{up or '<li>none</li>'}</ul>
<h2>Feeds</h2><table><tr><th>ID</th><th>UID</th><th>Last post</th><th>Last checked</th><th>Last error</th></tr>{feed_rows}</table>
<h2>Queue / in progress</h2><table><tr><th>Job</th><th>Status</th><th>Attempts</th><th>Label</th></tr>{queue_rows}</table>
<h2>Recent channel uploads</h2><table><tr><th>Job</th><th>Label</th><th>Bytes</th><th>Message ID</th><th>Uploaded</th></tr>{upload_rows}</table>
<h2>Errors</h2><table><tr><th>Job</th><th>Status</th><th>Error</th></tr>{error_rows}</table>
</body></html>"""
