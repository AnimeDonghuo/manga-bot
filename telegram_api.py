"""Minimal Telegram Bot API client (aiohttp) with FloodWait/retry handling and token redaction."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import aiohttp

from config import BOT_API_UPLOAD_LIMIT
from redact import redact

log = logging.getLogger("telegram")

MAX_RETRIES = 6


class TelegramError(RuntimeError):
    def __init__(self, message: str, code: int | None = None, permanent: bool = False):
        super().__init__(message)
        self.code = code
        self.permanent = permanent


class FileTooLargeForBotApi(TelegramError):
    pass


class TelegramClient:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org", session: aiohttp.ClientSession | None = None):
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._base = f"{self._api_base}/bot{token}"
        self._session = session
        self._own_session = session is None

    async def __aenter__(self) -> "TelegramClient":
        if self._session is None:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=120)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._own_session and self._session is not None:
            await self._session.close()

    def _safe(self, text: object) -> str:
        return redact(text, (self._token,))

    async def _call(self, method: str, data: dict[str, Any] | None = None, files: dict[str, tuple[str, bytes, str]] | None = None,
                    timeout: float | None = None) -> Any:
        assert self._session is not None, "use `async with TelegramClient(...)`"
        url = f"{self._base}/{method}"
        attempt = 0
        while True:
            attempt += 1
            try:
                if files:
                    form = aiohttp.FormData()
                    for k, v in (data or {}).items():
                        if v is not None:
                            form.add_field(k, str(v).lower() if isinstance(v, bool) else str(v))
                    for name, (filename, blob, ctype) in files.items():
                        form.add_field(name, blob, filename=filename, content_type=ctype)
                    resp = await self._session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=timeout))
                else:
                    resp = await self._session.post(url, json=data or {}, timeout=aiohttp.ClientTimeout(total=timeout or 60))
                async with resp:
                    raw = await resp.text()
                    status = resp.status
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= MAX_RETRIES:
                    raise TelegramError(f"{method}: network error after {attempt} attempts: {self._safe(exc)}") from None
                await asyncio.sleep(min(60, 2 ** attempt))
                continue
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"ok": False, "description": raw[:200]}
            if body.get("ok"):
                return body.get("result")
            desc = self._safe(body.get("description", "unknown error"))
            if status == 429 or (body.get("parameters") or {}).get("retry_after"):
                wait = int((body.get("parameters") or {}).get("retry_after", 5))
                log.warning("FloodWait on %s: sleeping %ss", method, wait)
                if attempt >= MAX_RETRIES * 4:
                    raise TelegramError(f"{method}: rate limited too long", code=429)
                await asyncio.sleep(wait + 1)
                continue
            if status >= 500 and attempt < MAX_RETRIES:
                await asyncio.sleep(min(60, 2 ** attempt))
                continue
            raise TelegramError(f"{method} failed ({status}): {desc}", code=status,
                                permanent=400 <= status < 500 and status != 429)

    async def get_me(self) -> dict[str, Any]:
        return await self._call("getMe")

    async def get_updates(self, offset: int, timeout: int = 25) -> list[dict[str, Any]]:
        return await self._call("getUpdates", {"offset": offset, "timeout": timeout,
                                               "allowed_updates": ["message", "callback_query"]}, timeout=timeout + 15)

    async def get_file(self, file_id: str) -> dict[str, Any]:
        return await self._call("getFile", {"file_id": file_id})

    async def download_file(self, file_id: str, max_bytes: int = 2 * 1024 * 1024) -> bytes:
        """Download a bot-received file (e.g. an uploaded .txt proxy list), size-capped."""
        assert self._session is not None, "use `async with TelegramClient(...)`"
        info = await self.get_file(file_id)
        file_path = str((info or {}).get("file_path") or "")
        if not file_path:
            raise TelegramError("getFile returned no file_path", permanent=True)
        url = f"{self._api_base}/file/bot{self._token}/{file_path}"
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                if resp.status != 200:
                    raise TelegramError(f"download failed ({resp.status})", code=resp.status,
                                        permanent=400 <= resp.status < 500)
                blob = await resp.content.read(max_bytes + 1)
        except aiohttp.ClientError as exc:
            raise TelegramError(f"download network error: {self._safe(exc)}") from None
        if len(blob) > max_bytes:
            raise TelegramError(f"file exceeds {max_bytes} bytes", permanent=True)
        return blob

    async def send_text(self, chat_id: str | int, text: str, parse_mode: str | None = None) -> dict[str, Any]:
        # parse_mode is None (default) for exact plain text; "HTML" only for text we converted
        # from Weibo's HTML `text` field, where links must stay embedded as in the post.
        data: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            data["parse_mode"] = parse_mode
        return await self._call("sendMessage", data)

    async def send_message(self, chat_id: str | int, text: str, parse_mode: str | None = None,
                           reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a message, optionally with an inline keyboard (used for /status and /redo)."""
        data: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = reply_markup
        return await self._call("sendMessage", data)

    async def edit_message_text(self, chat_id: str | int, message_id: int, text: str,
                                parse_mode: str | None = None,
                                reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        """Edit an existing message in place (leech-style /status refresh button)."""
        data: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text,
                                "disable_web_page_preview": True}
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup:
            data["reply_markup"] = reply_markup
        return await self._call("editMessageText", data)

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None,
                                    show_alert: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            data["text"] = text
        if show_alert:
            data["show_alert"] = True
        return await self._call("answerCallbackQuery", data)

    async def send_texts(self, chat_id: str | int, chunks: list[str],
                         parse_mode: str | None = None) -> list[int]:
        ids = []
        for chunk in chunks:
            msg = await self.send_text(chat_id, chunk, parse_mode=parse_mode)
            ids.append(int(msg["message_id"]))
        return ids

    async def _file_part(self, path: str) -> tuple[str, bytes, str]:
        size = os.path.getsize(path)
        if size > BOT_API_UPLOAD_LIMIT:
            raise FileTooLargeForBotApi(f"file is {size} bytes; Bot API limit is {BOT_API_UPLOAD_LIMIT}", permanent=True)
        with open(path, "rb") as fh:
            blob = fh.read()
        ctype = "video/mp4" if path.endswith(".mp4") else "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "application/octet-stream"
        return os.path.basename(path), blob, ctype

    async def send_photo(self, chat_id: str | int, path: str, caption: str | None = None) -> dict[str, Any]:
        part = await self._file_part(path)
        return await self._call("sendPhoto", {"chat_id": chat_id, "caption": caption}, files={"photo": part}, timeout=600)

    async def send_video(self, chat_id: str | int, path: str, *, duration: int, width: int, height: int,
                         caption: str | None = None, thumb_path: str | None = None,
                         parse_mode: str | None = None) -> dict[str, Any]:
        files = {"video": await self._file_part(path)}
        if thumb_path:
            files["thumbnail"] = await self._file_part(thumb_path)
        data: dict[str, Any] = {"chat_id": chat_id, "caption": caption, "duration": duration, "width": width,
                                "height": height, "supports_streaming": True}
        if parse_mode:
            data["parse_mode"] = parse_mode
        return await self._call("sendVideo", data, files=files, timeout=1800)

    async def send_document(self, chat_id: str | int, path: str, caption: str | None = None) -> dict[str, Any]:
        part = await self._file_part(path)
        return await self._call("sendDocument", {"chat_id": chat_id, "caption": caption}, files={"document": part}, timeout=1800)
