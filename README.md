# Weibo → Telegram monitor

Monitors public Weibo accounts and posts new text, images and every distinct video rendition to a Telegram channel.
State lives in MongoDB (metadata + GridFS media), so restarts and redeploys do not duplicate uploads.

## Layout

| File | Purpose |
|---|---|
| `main.py` | Entrypoint: web server, Telegram command loop, poller, workers, SIGTERM handling |
| `weibo.py` | Feed-input validation, post listing (guest cookies via m.weibo.cn), `text_raw` handling, dynamic rendition enumeration, yt-dlp download |
| `media.py` | ffprobe verification, faststart check/remux (stream copy), Telegram-sized thumbnails, SHA-256 |
| `store.py` | MongoDB state: unique job IDs (idempotency), leases, recovery, redo/force rules |
| `worker.py` | Pipeline: baseline polling, text/image/video jobs, GridFS durable copies, upload limits |
| `telegram_api.py` | Bot API client: FloodWait/retries, token redaction, explicit 50 MB guard |
| `bot.py` | Owner-only commands (every command checks `OWNER_USER_ID`) |
| `web.py` | `/healthz`, `/readyz`, owner-authenticated `/dashboard` |
| `proxy_pool.py` | `python proxy_pool.py check --proxy-file proxies.txt` (saves only verified proxies, mode 600) |
| `tests/` | 86 unit/integration tests (`pytest tests/`) |

## Environment variables (never commit these)

Required: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `OWNER_USER_ID`, `MONGODB_URI`, `MONGODB_DB`.
Optional: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` (needed for MTProto large-file uploads),
`WEIBO_PROXY_FILE` (default `proxies.txt`), `WEIBO_PROXY_POOL` (default `proxy_pool.json`), `PORT` (default 8080),
`DASHBOARD_PASSWORD` (enables the dashboard; user is `owner`), `LARGE_FILE_BACKEND` (`none` by default),
`POLL_INTERVAL_SECONDS` (default 300), `DOWNLOAD_DIR`, `FFMPEG_PATH`, `FFPROBE_PATH`.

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

## Large files: what is verified and what is not

- Bot API uploads are limited to 50 MB. Larger renditions are **recorded as `blocked`** with the reason and keep their durable GridFS copy; they are never silently skipped.
  They are sent once a large-file backend is enabled and `/redo <id>` is run.
- `LARGE_FILE_BACKEND=mtproto` is a placeholder: the MTProto uploader is not implemented until the backend is approved (see status below).

## Status

See the final report for what has been run live. Offline tests cover all logic paths; live Weibo, Telegram, MongoDB Atlas and Koyeb checks
have not been run from the build sandbox (no network access to those hosts and no credentials).
