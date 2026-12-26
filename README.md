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
| `web.py` | `/healthz`, `/readyz`, owner-authenticated `/dashboard` |
| `proxy_pool.py` | `python proxy_pool.py check --proxy-file proxies.txt` (saves only verified proxies, mode 600) |
| `mtproto_uploader.py` | Large-file MTProto path (cbgram), in-memory session |
| `tests/` | 95 offline tests. Run with `FFPROBE_PATH=<ffprobe> pytest tests/` (media tests need ffmpeg and ffprobe) |

## Environment variables (never commit these)

Required: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `OWNER_USER_ID`, `MONGODB_URI`, `MONGODB_DB`.
Optional: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` (needed for MTProto large-file uploads),
`WEIBO_COOKIE` (logged-in Weibo cookie, must contain `SUB=...` — effectively required to monitor feeds, see below),
`WEIBO_PROXY_FILE` (default `proxies.txt`), `WEIBO_PROXY_POOL` (default `proxy_pool.json`), `PORT` (default 8080),
`DASHBOARD_PASSWORD` (enables the dashboard; user is `owner`), `LARGE_FILE_BACKEND` (`none` by default),
`POLL_INTERVAL_SECONDS` (default 300), `DOWNLOAD_DIR`, `FFMPEG_PATH`, `FFPROBE_PATH`.

## Weibo login cookie (required for monitoring)

Timeline listing (`m.weibo.cn/api/container/getIndex`) rejects anonymous/guest sessions with
`ok=-100` ("no timeline data") — the guest visitor handshake alone no longer opens timelines.
Set `WEIBO_COOKIE` to the full `Cookie:` header from a logged-in browser session:

1. Log in to Weibo in a browser (a small/secondary account is enough) and open `https://m.weibo.cn/u/<any-uid>`.
2. DevTools (F12) → **Network** → reload → click the `getIndex` request (XHR/fetch, not the `OPTIONS` preflight).
3. Copy the whole `Cookie:` request-header value (it contains `SUB=_2A25...; SUBP=...; ...`).
4. Put it in the host secret `WEIBO_COOKIE` (Koyeb: service secrets). Never commit it, never paste it in git/logs/chat.
   Do not use "log out" in that browser afterwards — that kills the cookie; just close the tab.

The cookie is sent as-is to `m.weibo.cn` (primary) and `weibo.com/ajax/statuses/mymblog` (fallback),
and to yt-dlp for video extraction. If a feed shows `last_error` mentioning `WEIBO_COOKIE`/`ok=-100`,
the cookie has expired — repeat the steps above (typically every few weeks/months). Without it, the
bot still starts and health checks pass, but polling fails and nothing reaches Telegram.
`proxy_pool.py check` uses the same `WEIBO_COOKIE` from the environment.

## Commands (owner only)

`/start /help /ping /rss /addrss <uid-or-url>... /remrss <id>... /about /stats /status [id] /redo <feed-id> [--force] /restart`

- `/redo` pages through history, enqueues missing work and resumes failed/blocked jobs. Uploaded items are skipped.
  `--force` explicitly re-sends everything for that feed (duplicates in the channel are expected in that case).
- Non-owner messages get no reply and no data; the attempt is logged by user ID only.

## Koyeb

- Build: Dockerfile in repo root. Port: `PORT` (container binds `0.0.0.0`).
- Health check: HTTP `GET /healthz` on the service port (liveness). Use `GET /readyz` for readiness (MongoDB + worker heartbeat).
- Restart policy: automatic restart on failure. SIGTERM triggers a drain: in-flight job finishes, leases are released.
- Put every variable above in Koyeb secrets, not in the repo.
- Run **exactly one** instance per bot token. A second poller (old deploy still running, another
  service with the same token, or a local `python main.py`) causes Telegram `409 Conflict` on
  `getUpdates` and bot commands stop arriving. Scale/delete the duplicate; a set webhook for the
  same token causes the same conflict.

## Large files (over 50 MB)

- `LARGE_FILE_BACKEND=none` (default): files over 50 MB are recorded as `blocked` with the reason, keep their durable GridFS copy, and are never silently skipped.
- `LARGE_FILE_BACKEND=mtproto`: files over 50 MB go through `mtproto_uploader.py` (cbgram 3.1.9, bot token + `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`, in-memory session, no proxy). Files at or under 50 MB still use the Bot API.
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
