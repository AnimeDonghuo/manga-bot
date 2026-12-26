"""Environment-driven settings. No credentials are ever hard-coded."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

REQUIRED = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHANNEL_ID",
    "OWNER_USER_ID",
    "MONGODB_URI",
    "MONGODB_DB",
)
OPTIONAL_FOR_MTPROTO = ("TELEGRAM_API_ID", "TELEGRAM_API_HASH")

BOT_API_UPLOAD_LIMIT = 50 * 1024 * 1024  # Bot API cloud upload limit for bots


class ConfigError(RuntimeError):
    pass


@dataclass
class Settings:
    bot_token: str = field(repr=False)
    channel_id: str
    owner_user_id: int
    mongo_uri: str = field(repr=False)
    mongo_db: str
    port: int = 8080
    api_id: int | None = None
    api_hash: str | None = field(default=None, repr=False)
    proxy_file: str = "proxies.txt"
    proxy_pool_file: str = "proxy_pool.json"
    dashboard_password: str | None = field(default=None, repr=False)
    poll_interval: int = 300
    download_dir: str = "/tmp/weibo-bot"
    large_file_backend: str = "none"  # "none" (blocked/reported) or "mtproto" (after approval)
    # Full logged-in browser Cookie header for weibo.com/m.weibo.cn (must contain SUB=...).
    # Timeline listing rejects guest sessions with ok=-100, so this is effectively required
    # to monitor any feed. Never commit it; set it as a host secret (see README).
    weibo_cookie: str = field(default="", repr=False)
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    secrets: tuple[str, ...] = field(default=(), repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        missing = [k for k in REQUIRED if not env.get(k)]
        if missing:
            raise ConfigError("missing required environment variables: " + ", ".join(missing))
        try:
            owner = int(env["OWNER_USER_ID"])
        except ValueError as exc:
            raise ConfigError("OWNER_USER_ID must be an integer") from exc
        api_id = env.get("TELEGRAM_API_ID")
        api_hash = env.get("TELEGRAM_API_HASH")
        backend = env.get("LARGE_FILE_BACKEND", "none")
        if backend not in ("none", "mtproto"):
            raise ConfigError("LARGE_FILE_BACKEND must be 'none' or 'mtproto'")
        if backend == "mtproto" and not (api_id and api_hash):
            raise ConfigError("LARGE_FILE_BACKEND=mtproto requires TELEGRAM_API_ID and TELEGRAM_API_HASH")
        weibo_cookie = (env.get("WEIBO_COOKIE") or "").strip()
        if weibo_cookie and "SUB=" not in weibo_cookie.replace(" ", ""):
            raise ConfigError(
                "WEIBO_COOKIE must contain SUB=...; copy the full Cookie header from a logged-in "
                "m.weibo.cn getIndex request (see README)")
        secrets = tuple(s for s in (env["TELEGRAM_BOT_TOKEN"], api_hash or "", env["MONGODB_URI"],
                                    weibo_cookie, env.get("DASHBOARD_PASSWORD", "")) if s)
        return cls(
            bot_token=env["TELEGRAM_BOT_TOKEN"],
            channel_id=env["TELEGRAM_CHANNEL_ID"],
            owner_user_id=owner,
            mongo_uri=env["MONGODB_URI"],
            mongo_db=env["MONGODB_DB"],
            port=int(env.get("PORT", "8080")),
            api_id=int(api_id) if api_id else None,
            api_hash=api_hash or None,
            proxy_file=env.get("WEIBO_PROXY_FILE", "proxies.txt"),
            proxy_pool_file=env.get("WEIBO_PROXY_POOL", "proxy_pool.json"),
            dashboard_password=env.get("DASHBOARD_PASSWORD") or None,
            poll_interval=int(env.get("POLL_INTERVAL_SECONDS", "300")),
            download_dir=env.get("DOWNLOAD_DIR", "/tmp/weibo-bot"),
            large_file_backend=backend,
            weibo_cookie=weibo_cookie,
            ffmpeg=env.get("FFMPEG_PATH", "ffmpeg"),
            ffprobe=env.get("FFPROBE_PATH", "ffprobe"),
            secrets=secrets,
        )
