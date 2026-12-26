"""HTTP surface: / (browser landing/redirect), /healthz, /readyz, owner-only /dashboard."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import time
from datetime import timedelta
from typing import Any, Callable

from aiohttp import web

from proxy_pool import ProxyFormatError, normalize_proxy, redact_proxy
from redact import redact
from store import utcnow

HEARTBEAT_MAX_AGE = timedelta(seconds=120)
DASHBOARD_USER = "owner"
DASHBOARD_COOKIE = "dashboard_session"
SESSION_MAX_AGE = 7 * 24 * 3600  # password-login cookie lifetime (seconds)
PROXY_LINE_LIMIT = 5000  # proxy lines processed per upload (the rest is reported, never silent)


def _check_basic(request: web.Request, password: str) -> bool:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        user, _, pwd = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(user, DASHBOARD_USER) and hmac.compare_digest(pwd, password)


def _session_token(password: str, expires: int) -> str:
    """Stateless signed session token: v1.<expiry>.<hmac> (invalidated if the password rotates)."""
    key = hashlib.sha256(f"weibo-telegram-dashboard:{password}".encode()).digest()
    sig = hmac.new(key, f"v1.{expires}".encode(), hashlib.sha256).hexdigest()
    return f"v1.{expires}.{sig}"


def _valid_session(request: web.Request, password: str) -> bool:
    raw = request.cookies.get(DASHBOARD_COOKIE, "")
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        expires = int(parts[1])
    except ValueError:
        return False
    if expires < int(time.time()):
        return False
    return hmac.compare_digest(raw, _session_token(password, expires))


def _authenticated(request: web.Request, password: str) -> bool:
    """Owner Basic auth (scripts/API) or the password-only login cookie (browser)."""
    return _check_basic(request, password) or _valid_session(request, password)


def _is_secure(request: web.Request) -> bool:
    return (request.url.scheme == "https"
            or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
            or request.headers.get("X-Forwarded-Ssl", "").lower() == "on")


def _root_page(dashboard_enabled: bool) -> str:
    """Data-free landing page for the service root (scripts/probes that don't ask for HTML)."""
    if dashboard_enabled:
        action = ('<p><a href="/dashboard/login">Open owner dashboard</a></p>'
                  '<p>Sign in with your dashboard password '
                  '(the <code>DASHBOARD_PASSWORD</code> set on Koyeb) — no username needed.</p>')
    else:
        action = ('<p>Dashboard disabled: set <code>DASHBOARD_PASSWORD</code> on Koyeb, '
                  'redeploy, then open the dashboard.</p>')
    return ('<!doctype html><html><head><meta charset="utf-8">'
            "<title>Weibo → Telegram bot</title>"
            "<style>body{font-family:system-ui,sans-serif;margin:24px;background:#fafafa;color:#222}"
            "a{color:#0b5cad;font-weight:600}</style></head><body>"
            "<h1>Weibo → Telegram</h1><p>Service is running.</p>" + action +
            '<p><a href="/healthz">/healthz</a> · <a href="/readyz">/readyz</a></p>'
            "</body></html>")


def _login_page(message: str = "") -> str:
    """Password-only sign-in form — no username field, no browser Basic prompt."""
    note = f"<p>{html.escape(message)}</p>" if message else ""
    return ('<!doctype html><html><head><meta charset="utf-8">'
            "<title>Owner login required</title>"
            "<style>body{font-family:system-ui,sans-serif;margin:24px;background:#fafafa;color:#222}"
            "input,button{font-size:16px;padding:8px}label{display:block;margin:12px 0}</style></head><body>"
            "<h1>Owner login required</h1>" + note +
            "<p>Enter the dashboard password (your <code>DASHBOARD_PASSWORD</code> on Koyeb).</p>"
            '<form method="post" action="/dashboard/login">'
            '<label>Dashboard password <input type="password" name="password" autocomplete="current-password" required autofocus></label> '
            '<button type="submit">Sign in</button></form>'
            '<p><a href="/">Service home</a></p></body></html>')

PROXY_SCRIPT = """<script>
function proxyMsg(t){var el=document.getElementById('proxyMsg'); if(el){el.textContent=t;}}
async function addProxies(){
  var btn=document.getElementById('addProxyBtn');
  var file=document.getElementById('proxyFile').files[0];
  var text=document.getElementById('proxyText').value;
  if(!file && !text.trim()){proxyMsg('Paste proxy URLs or choose a .txt file first.');return;}
  if(btn){btn.disabled=true;}
  proxyMsg(file?('Uploading '+file.name+' ('+file.size+' bytes)… saving, please wait'):'Saving proxies, please wait…');
  try{
    var r;
    if(file){
      var form=new FormData();
      form.append('file', file);
      r=await fetch('/dashboard/proxies',{method:'POST',body:form});
    }else{
      r=await fetch('/dashboard/proxies',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:text})});
    }
    var data=await r.json().catch(function(){return {};});
    if(!r.ok){proxyMsg('Failed ('+r.status+'): '+(data.error||'session expired? reload and log in again'));if(btn){btn.disabled=false;}return;}
    var inv=(typeof data.invalid_count==='number')?data.invalid_count:(data.invalid?data.invalid.length:0);
    var msg='Done: added '+data.added+', already present '+data.skipped+', invalid '+inv+' (of '+(data.received||'?')+' proxy lines).';
    if(data.truncated){msg+=' Only the first 5000 lines were processed — upload the rest in a second file.';}
    msg+=' Format-checked and saved; live-test with Telegram /checkproxy. Reloading list…';
    proxyMsg(msg);
    setTimeout(function(){location.reload();},3000);
  }catch(e){proxyMsg('Request failed: '+e);if(btn){btn.disabled=false;}}
}
async function delProxy(masked){
  if(!confirm('Remove proxy '+masked+'?')){return;}
  var r=await fetch('/dashboard/proxies?url='+encodeURIComponent(masked),{method:'DELETE'});
  if(r.ok){location.reload();}else{proxyMsg('Remove failed ('+r.status+')');}
}
</script>"""


def build_app(store: Any, dashboard_password: str | None, worker_ids: Callable[[], list[str]]) -> web.Application:
    app = web.Application(client_max_size=4 * 1024 * 1024)  # dashboard .txt proxy uploads can be a few MB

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
        if not _authenticated(request, dashboard_password):
            if "text/html" in request.headers.get("Accept", "").lower():
                return web.Response(status=302, headers={"Location": "/dashboard/login"},
                                    text="Redirecting to /dashboard/login")
            return web.Response(status=401, text=_login_page(), content_type="text/html",
                                headers={"WWW-Authenticate": 'Basic realm="owner"'})
        return web.Response(text=render_dashboard(store), content_type="text/html")

    async def dashboard_login(request: web.Request) -> web.Response:
        """Password-only sign-in (sets a signed session cookie); GET shows the form."""
        if not dashboard_password:
            return web.Response(status=503, text="Dashboard disabled: set DASHBOARD_PASSWORD.")
        if _authenticated(request, dashboard_password):
            return web.Response(status=302, headers={"Location": "/dashboard"})
        if request.method == "GET":
            return web.Response(text=_login_page(), content_type="text/html")
        try:
            form = await request.post()
            supplied = str(form.get("password") or "")
        except Exception:  # noqa: BLE001 - a malformed form counts as a failed sign-in
            supplied = ""
        if not hmac.compare_digest(supplied, dashboard_password):
            return web.Response(status=401, text=_login_page("Wrong password — please try again."),
                                content_type="text/html")
        expires = int(time.time()) + SESSION_MAX_AGE
        resp = web.Response(status=302, headers={"Location": "/dashboard"})
        resp.set_cookie(DASHBOARD_COOKIE, _session_token(dashboard_password, expires),
                        max_age=SESSION_MAX_AGE, path="/", httponly=True, samesite="Lax",
                        secure=_is_secure(request))
        return resp

    async def dashboard_logout(request: web.Request) -> web.Response:
        resp = web.Response(status=302, headers={"Location": "/dashboard/login"})
        resp.set_cookie(DASHBOARD_COOKIE, "", max_age=0, path="/", httponly=True, samesite="Lax",
                        secure=_is_secure(request))
        return resp

    async def root(request: web.Request) -> web.Response:
        # Browsers opening the service URL land on the dashboard login instead of raw JSON.
        # Non-browser probes/scripts keep a data-free 200 (and /healthz stays the canonical
        # liveness endpoint). Valid owner credentials serve the dashboard directly here too.
        if dashboard_password and _authenticated(request, dashboard_password):
            return await dashboard(request)
        accept = request.headers.get("Accept", "").lower()
        if dashboard_password and "text/html" in accept:
            return web.Response(status=302, headers={"Location": "/dashboard/login"},
                                text="Redirecting to /dashboard/login")
        if "application/json" in accept and "text/html" not in accept:
            state = "owner login required" if dashboard_password else "disabled: set DASHBOARD_PASSWORD"
            return web.json_response({"status": "ok", "dashboard": state})
        return web.Response(text=_root_page(bool(dashboard_password)), content_type="text/html")

    async def proxies_api(request: web.Request) -> web.Response:
        """Owner-only proxy management (same Basic auth as the dashboard).

        GET    /dashboard/proxies            -> masked list (credentials never returned)
        POST   /dashboard/proxies            -> JSON {url|proxies[]|text}, form fields
                                                (proxies/proxy/text/file), or raw text body,
                                                one proxy URL per line (upload a .txt file)
        DELETE /dashboard/proxies?url=<full-or-masked-url>
        """
        if not dashboard_password:
            return web.json_response({"error": "Dashboard disabled: set DASHBOARD_PASSWORD."}, status=503)
        if not _authenticated(request, dashboard_password):
            return web.json_response({"error": "Authentication required"}, status=401,
                                     headers={"WWW-Authenticate": 'Basic realm="owner"'})
        if not hasattr(store, "list_proxies"):
            return web.json_response({"error": "Proxy storage unavailable."}, status=503)

        def docs() -> list[dict[str, Any]]:
            if hasattr(store, "list_proxy_docs"):
                return store.list_proxy_docs()
            return [{"url": u} for u in store.list_proxies()]

        if request.method == "GET":
            current = docs()
            return web.json_response({"count": len(current),
                                      "proxies": [redact_proxy(d["url"]) for d in current]})
        if request.method == "DELETE":
            raw = request.query.get("url", "")
            if not raw and request.content_type == "application/json":
                try:
                    raw = str((await request.json()).get("url") or "")
                except Exception:  # noqa: BLE001
                    raw = ""
            target = next((d["url"] for d in docs() if d["url"] == raw or redact_proxy(d["url"]) == raw), None)
            if target is None or not store.remove_proxy(target):
                return web.json_response({"error": "No such saved proxy."}, status=404)
            return web.json_response({"removed": redact_proxy(target)})
        # POST
        lines: list[str] = []
        ct = request.content_type or ""
        try:
            if ct == "application/json":
                data = await request.json()
                if isinstance(data, dict):
                    if isinstance(data.get("proxies"), list):
                        lines = [str(x) for x in data["proxies"]]
                    elif data.get("url"):
                        lines = [str(data["url"])]
                    elif data.get("text"):
                        lines = str(data["text"]).splitlines()
            elif ct in ("multipart/form-data", "application/x-www-form-urlencoded"):
                form = await request.post()
                for key in ("proxies", "proxy", "text", "file"):
                    value = form.get(key)
                    if value is None:
                        continue
                    fileobj = getattr(value, "file", None)
                    if fileobj is not None:  # uploaded .txt file part
                        raw_bytes = fileobj.read()
                        if asyncio.iscoroutine(raw_bytes):
                            raw_bytes = await raw_bytes
                        lines += raw_bytes.decode("utf-8", "replace").splitlines()
                    elif isinstance(value, str):
                        lines += value.splitlines()
            else:
                lines = (await request.read()).decode("utf-8", "replace").splitlines()
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"error": f"Could not parse request: {type(exc).__name__}"}, status=400)
        valid: list[str] = []
        invalid: list[dict[str, str]] = []
        invalid_count = 0
        received = 0
        truncated = 0
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            received += 1
            if received > PROXY_LINE_LIMIT:
                truncated += 1
                continue
            try:
                valid.append(normalize_proxy(s))
            except ProxyFormatError as exc:
                invalid_count += 1
                if len(invalid) < 50:  # response list is capped; the total count is exact
                    invalid.append({"value": redact_proxy(s), "error": str(exc)})
        if hasattr(store, "add_proxies"):
            added, skipped = store.add_proxies(valid, source="dashboard")
        else:
            added = sum(1 for u in valid if store.add_proxy(u, source="dashboard"))
            skipped = len(valid) - added
        current = docs()
        return web.json_response({"added": added, "skipped": skipped, "invalid": invalid,
                                  "invalid_count": invalid_count, "received": received,
                                  "processed": min(received, PROXY_LINE_LIMIT), "truncated": truncated,
                                  "count": len(current),
                                  "proxies": [redact_proxy(d["url"]) for d in current]})

    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", readyz)
    app.router.add_get("/", root)
    app.router.add_get("/dashboard", dashboard)
    app.router.add_get("/dashboard/login", dashboard_login)
    app.router.add_post("/dashboard/login", dashboard_login)
    app.router.add_get("/dashboard/logout", dashboard_logout)
    app.router.add_get("/dashboard/proxies", proxies_api)
    app.router.add_post("/dashboard/proxies", proxies_api)
    app.router.add_delete("/dashboard/proxies", proxies_api)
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
    proxy_docs = store.list_proxy_docs() if hasattr(store, "list_proxy_docs") else []
    proxy_rows = "".join(
        f'<li>{_e(redact_proxy(d["url"]))} <button type="button" data-proxy="{_e(redact_proxy(d["url"]))}" '
        f'onclick="delProxy(this.dataset.proxy)">remove</button></li>' for d in proxy_docs)
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Weibo → Telegram dashboard</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;background:#fafafa;color:#222}}
table{{border-collapse:collapse;width:100%;margin-bottom:24px;background:#fff}}
td,th{{border:1px solid #ddd;padding:6px 8px;font-size:13px;text-align:left;word-break:break-all}}
h2{{margin-top:28px}}</style></head><body>
<h1>Weibo → Telegram</h1>
<p>Feeds: <b>{_e(s['feeds'])}</b> · Posts: <b>{_e(s['posts'])}</b> · Failed: <b>{_e(s['failed'])}</b> · Blocked: <b>{_e(s['blocked'])}</b></p>
<p>Jobs by status: {_e(s['jobs'])}</p>
<p><a href="#proxies">Proxies</a> · <a href="#feeds">Feeds</a> · <a href="#queue">Queue</a> · <a href="#uploads">Uploads</a> · <a href="#errors">Errors</a> · <a href="/dashboard/logout">Log out</a></p>
<h2 id="proxies">Proxies</h2>
<p>Saved proxies are tried automatically when the direct connection fails — for Weibo pages/downloads <b>and</b> for translation endpoints (Google/Edge/MyMemory), so a proxy with a different IP can bypass per-IP rate limits on Koyeb's shared egress.
You can also add them from Telegram with <code>/addproxy</code>. Passwords are masked below; proxies are stored in MongoDB. Large .txt uploads (up to 5000 lines) show progress and counts below before the list reloads. Format-checked here; live-test single proxies with Telegram <code>/checkproxy</code>.</p>
<ul>{proxy_rows or '<li>none saved</li>'}</ul>
<p><textarea id="proxyText" rows="4" cols="70" placeholder="socks5://user:pass@host:port (one per line)"></textarea></p>
<p><input type="file" id="proxyFile" accept=".txt,text/plain"> <button type="button" id="addProxyBtn" onclick="addProxies()">Add proxies</button></p>
<p id="proxyMsg"></p>
<h2>Uploads</h2><ul>{up or '<li>none</li>'}</ul>
<h2 id="feeds">Feeds</h2><table><tr><th>ID</th><th>UID</th><th>Last post</th><th>Last checked</th><th>Last error</th></tr>{feed_rows}</table>
<h2 id="queue">Queue / in progress</h2><table><tr><th>Job</th><th>Status</th><th>Attempts</th><th>Label</th></tr>{queue_rows}</table>
<h2 id="uploads">Recent channel uploads</h2><table><tr><th>Job</th><th>Label</th><th>Bytes</th><th>Message ID</th><th>Uploaded</th></tr>{upload_rows}</table>
<h2 id="errors">Errors</h2><table><tr><th>Job</th><th>Status</th><th>Error</th></tr>{error_rows}</table>
{PROXY_SCRIPT}\n</body></html>"""
