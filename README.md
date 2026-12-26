# Weibo → Telegram monitor

Monitors public Weibo accounts and posts new text, images and every distinct video rendition to a Telegram channel.
State lives in MongoDB (metadata + GridFS media), so restarts and redeploys do not duplicate uploads.

## Layout

| File | Purpose |
|---|---|
| `main.py` | Entrypoint: web server, Telegram command loop, poller, workers, SIGTERM handling |
| `weibo.py` | Feed-input validation, post listing (m.weibo.cn container API with weibo.com `mymblog` fallback; logged-in `WEIBO_COOKIE`, guest-visitor fallback), `text_raw` handling, dynamic rendition enumeration, yt-dlp download |
| `media.py` | ffprobe verification, faststart check/remux (stream copy), Telegram-sized thumbnails, SHA-256 |
| `store.py` | MongoDB state: unique job IDs (idempotency), leases, recovery, redo/force rules |
| `worker.py` | Pipeline: baseline polling, text/image/video jobs, GridFS durable copies, upload limits |
| `telegram_api.py` | Bot API client: FloodWait/retries, token redaction, explicit 50 MB guard |
| `bot.py` | Owner-only commands (every command checks `OWNER_USER_ID`) |
| `web.py` | `/` browser landing/redirect, `/healthz`, `/readyz`, owner-authenticated `/dashboard` + `/dashboard/proxies` API/UI |
| `proxy_pool.py` | Proxy pool: `python proxy_pool.py check --proxy-file proxies.txt` (verified only, mode 600); selector also uses MongoDB-saved proxies |
| `mtproto_uploader.py` | Large-file MTProto path (cbgram), in-memory session |
| `tests/` | 95 offline tests. Run with `FFPROBE_PATH=<ffprobe> pytest tests/` (media tests need ffmpeg and ffprobe) |

## Environment variables (never commit these)

Required: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `OWNER_USER_ID`, `MONGODB_URI`, `MONGODB_DB`.
Optional: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` (needed for MTProto large-file uploads),
`WEIBO_COOKIE` (logged-in Weibo cookie, must contain `SUB=...` — optional for monitoring the latest posts, required for deep history, see below),
`WEIBO_PROXY_FILE` (default `proxies.txt`), `WEIBO_PROXY_POOL` (default `proxy_pool.json`), `PORT` (default 8080),
`DASHBOARD_PASSWORD` (enables the dashboard; browser sign-in is password-only, Basic user `owner` still works for API/scripts), `LARGE_FILE_BACKEND` (`none` by default),
`POLL_INTERVAL_SECONDS` (default 300), `DOWNLOAD_DIR`, `FFMPEG_PATH`, `FFPROBE_PATH`.

Polling decides "new post" by **date/time first, list position never**: each feed keeps a watermark
(the newest post datetime + id ever seen). The API lists a pinned post first regardless of age, so
position is untrustworthy — an unseen post is uploaded only if its date/time (id as tie-breaker for
same-second posts) is newer than the watermark. A post that appears only because it got pinned is
recorded as seen but **not** uploaded; genuinely new posts are still detected even when a pinned post
sits above them. The first successful check of a feed is a baseline (recorded, not sent).

## Guest access vs. logged-in cookie (which do you need?)

The current Weibo **visitor tier** (`genvisitor2` guest session, no account) serves the **latest
timeline page** — newest posts with text, images and video. That is all polling needs, so monitoring
works guest-only **as long as your server IP is not flagged**. Deeper pages (scrolling history,
`/redo` backfill) are login-gated for guests; in guest mode `/redo` gracefully returns the latest
posts it can see instead of erroring. On a flagged **datacenter IP** (e.g. Koyeb) even page 1 may be
walled (`ok=-100`) — that is an IP reputation problem, not a login problem: use a proxy (below).

So: no Weibo account? Run guest + (if needed) a clean proxy. Want full history and maximum
reliability? Set `WEIBO_COOKIE` to the full `Cookie:` header from a logged-in browser session:

1. Log in to Weibo in a browser (a small/secondary account is enough) and open `https://m.weibo.cn/u/<any-uid>`.
2. DevTools (F12) → **Network** → reload → click the `getIndex` request (XHR/fetch, not the `OPTIONS` preflight).
3. Copy the whole `Cookie:` request-header value (it contains `SUB=_2A25...; SUBP=...; ...`).
4. Put it in the host secret `WEIBO_COOKIE` (Koyeb: service secrets). Never commit it, never paste it in git/logs/chat.
   Do not use "log out" in that browser afterwards — that kills the cookie; just close the tab.

The cookie is sent as-is to `m.weibo.cn` (primary) and `weibo.com/ajax/statuses/mymblog` (fallback),
and to yt-dlp for video extraction. If a feed shows `last_error` mentioning `WEIBO_COOKIE`/`ok=-100`,
the cookie has expired — repeat the steps above (typically every few weeks/months).
`proxy_pool.py check` uses the same `WEIBO_COOKIE` from the environment.

## Proxies (Telegram bot or dashboard UI)

Proxies are tried automatically, in order, only after the direct connection fails:
direct → `proxy_pool.json` file pool → proxies saved in MongoDB. They are used for Weibo fetches/downloads
**and for translation endpoints** (the `/tra` live test, `/rss` feed names, and post translations). Because
translation rate limits are per egress IP, a saved proxy with a different IP can bypass limits hit on
Koyeb's shared direct IP — add one below, then run `/tra en` again and the reply shows which route worked.
Add saved proxies either way:

- **Telegram:** `/addproxy <scheme://[user:pass@]host:port> [more]`, `/proxy` to list (passwords masked),
  `/delproxy <proxy-url>` to remove, `/checkproxy <proxy-url>` to live-test one in the background
  (latest-post API + video bytes; a passing proxy is auto-saved). You can also send a .txt file (one proxy per line, up to 5000 lines / 2 MB) as a Telegram document and the bot bulk-saves it with a saved/invalid count summary.
- **Dashboard:** open the service URL (browsers redirect from `/` to `/dashboard`) or go straight to
  `/dashboard`; sign in with `DASHBOARD_PASSWORD` (password-only page — no username asked). **Proxies** section — paste URLs (one per line)
  or upload a `.txt` file with the file picker, then **Add proxies** (progress + added/skipped/invalid counts are shown before the list reloads; up to 5000 lines per upload); remove with the per-row button.
  API equivalents: `GET/POST/DELETE /dashboard/proxies` (same owner Basic auth; POST accepts JSON
  `{text|url|proxies[]}`, form fields, an uploaded file part, or a raw text body). Credentials are
  never returned by the API/UI (masked), and saved proxies live in MongoDB so they survive redeploys.
- **CLI (offline):** `python proxy_pool.py check --proxy-file proxies.txt` still verifies a list and
  saves only working ones to `proxy_pool.json` (mode 600).

## Commands (owner only)

`/start /help /ping /rss /addrss <uid-or-url>... /remrss <id>... /about /stats /status [id] /redo <feed-id> [--force] /tra [code|off] /proxy /addproxy <proxy>... /delproxy <proxy> /checkproxy <proxy> /restart`

- `/redo` pages through history, enqueues missing work and resumes failed/blocked jobs. Uploaded items are skipped.
  `--force` explicitly re-sends everything for that feed (duplicates in the channel are expected in that case).
- `/status` shows a leech-bot-style summary of **active jobs only** (queued/running/failed/blocked —
  completed jobs no longer clutter it; the header still shows total counts): numbered tasks with
  progress bars (`[●●●○○] 50%` — real % for text/image jobs, status-based otherwise), size/duration,
  elapsed "Past", human error hints, and a BOT STATS footer (CPU/RAM/FREE/UP). The message carries a
  persistent **🔄 Refresh** button that edits the same message in place; `/status <post-id>` or
  `/status <job-id>` shows the full detail for one job (including completed ones).
- `/tra` picks the **post translation language** with buttons (English, Hindi, Spanish, French,
  German, Italian, Portuguese, Russian, Japanese, Korean, or Off). The choice is remembered in
  MongoDB and applied to every new post — text posts and video-caption bodies are translated before
  sending (links/hashtags structure, the `[720p]` tag, date line and source URL are preserved).
  `/tra <code|name|off>` sets it directly and immediately runs a **live test translation** so you
  can see whether the endpoints are reachable from the server right now. Translation tries three
  free keyless endpoints in order (Google Translate public endpoint, then Microsoft Edge, then
  MyMemory) via the normal direct→proxy fallback — multiple providers matter because Google
  rate-limits shared datacenter IPs (Koyeb) and MyMemory's anonymous quota is per-IP, so either
  can be exhausted while the others still work. The last translation error (if any) is shown in
  `/about` and `/tra`; if every endpoint is unreachable the
  **original text is sent** — posts are never lost over translation. Already-sent posts are not retro-translated.
- `/redo <feed-id>` now **asks first** with inline buttons — 🔁 failed/blocked/missing only,
  📤 all latest posts, 🎬 videos only — instead of starting immediately. The same choices work as
  text: `/redo <id> missing|all|videos`, and `--force` still means "all".
- Posts are sent as clean formatted text: when the mobile API omits `text_raw`, its HTML `text` is
  converted so links stay **embedded as hyperlinks** exactly as in the post (no raw `<a>`/`<span>`
  markup). Video captions follow leech-bot style — `[720p]` quality + the original post text
  (links embedded) + the source URL last, truncated to Telegram's 1024-char caption limit.
- Every post carries its **source account name** (`📡 Perfect World Animation`, translated per
  `/tra`) plus its Weibo date in normal style (e.g. `📅 26 Dec 2026`): as footer lines on text posts,
  in the first image caption, and in video captions (source line, then date, then source URL).
  `/rss` likewise shows each feed's account name (translated per `/tra`) next to its uid — so at a
  glance you can see which account and which date every post belongs to.
- Non-owner messages get no reply and no data; the attempt is logged by user ID only.

## Koyeb

- Build: Dockerfile in repo root. Port: `PORT` (container binds `0.0.0.0`).
- Health check: HTTP `GET /healthz` on the service port (liveness). Use `GET /readyz` for readiness (MongoDB + worker heartbeat).
- Dashboard: open the service URL in a browser — `/` redirects to `/dashboard`, sign in with `DASHBOARD_PASSWORD` (password-only — no username asked)
  (set it in Koyeb env and redeploy if missing; the landing page says so too). Scripts/probes that don't send
  `Accept: text/html` still get a data-free 200 JSON/landing response at `/`, so root health probes keep passing.
- Restart policy: automatic restart on failure. SIGTERM triggers a drain: in-flight job finishes, leases are released.
- Put every variable above in Koyeb secrets, not in the repo.
- Run **exactly one** instance per bot token. A second poller (old deploy still running, another
  service with the same token, or a local `python main.py`) causes Telegram `409 Conflict` on
  `getUpdates` and bot commands stop arriving. Scale/delete the duplicate; a set webhook for the
  same token causes the same conflict.

## Large files (over 50 MB)

- `LARGE_FILE_BACKEND=none` (default): files over 50 MB are recorded as `blocked` with the reason, keep their durable GridFS copy, and are never silently skipped.
The uploader resolves the destination peer before the first send (a fresh MTProto session otherwise fails with PEER_ID_INVALID on numeric ids; digit-string ids are normalized to int because this fork treats them as phone numbers), primes pyrogram's peer storage via `fetch_peers`, and **persists the peer in MongoDB** — for the owner DM it harvests the peer from the session dialogs when `users.GetUsers(access_hash=0)` yields no hash. If Telegram ever invalidates a saved peer, it is forgotten, re-resolved and the send retried once.
  Setup on Koyeb: (1) go to https://my.telegram.org/apps and create an app (any name/platform) to get
  an `api_id` and `api_hash`; (2) set **three** env vars — `LARGE_FILE_BACKEND=mtproto`,
  `TELEGRAM_API_ID=<id>`, `TELEGRAM_API_HASH=<hash>`; (3) redeploy. The bot-token session itself needs
  no extra login steps — the code logs in with your bot token over MTProto. At startup the logs will
  say `mtproto: session OK` (or the exact failure); `/about` also shows `MTProto ON/OFF`. Then run
  `/redo <feed-id>` (missing) so the blocked >50 MB jobs retry from their saved GridFS copies.
  Setting only one of the three vars leaves MTProto off (blocked jobs say so; if the
  credentials are present but LARGE_FILE_BACKEND is missing, /about says so explicitly), and `mtproto` without
  `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` fails startup with a clear config error.
- After enabling the backend, run `/redo <feed-id>` to resume blocked files from GridFS (no re-download).
- The MTProto path has offline tests only (fake client). A live upload test and a speed benchmark have **not** been run.

## Provenance: cbgram / cbcrypto (user-approved, with risks)

Checked from PyPI and the installed wheels on the build sandbox:
- `cbgram` 3.1.9 is a fork of Pyrogram 2.0.106 that installs under the `pyrogram` package name. About 2,000 files differ from upstream.
  The fork adds a web-proxy carrier (MTProto tunnelled over HTTP relays), a stream server that binds `0.0.0.0:8080` by default, and a Rust "core" that is on by default.
  Those features are not used here: no proxy is configured for the MTProto client, and `stream_link` is never called. Keep it that way.
- `cbcrypto` 0.6.1 ships a compiled `.so` with no public source in the wheel.
- The GitHub repo (`abhiadi23/cbgram`) was created about six weeks before this check, has a single personal owner and 6 stars. Its docs URL is a placeholder.

The user accepted these risks and chose to proceed. Pin and review them again before any upgrade.

## Status

See the final report for what has been run live. Offline tests cover all logic paths; live Weibo, Telegram, MongoDB Atlas and Koyeb checks
have not been run from the build sandbox (no network access to those hosts and no credentials — in particular no
`WEIBO_COOKIE`, so live timeline behaviour could not be verified there; after deploying, confirm with `/status` in Telegram).
