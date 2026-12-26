"""Post-text translation (owner-chosen language via /tra).

Uses Google Translate's public endpoint (no API key). Translation is best-effort:
any failure raises, and the worker falls back to sending the original text, so a
post is never lost because translation was unreachable.
"""
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

import weibo

log = logging.getLogger("translator")

GOOGLE_URL = "https://translate.googleapis.com/translate_a/single"

# Languages offered by /tra (code -> display name).
LANGS: dict[str, str] = {
    "en": "English",
    "hi": "Hindi",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ru": "Russian",
    "ja": "Japanese",
    "ko": "Korean",
}

_CHUNK_LIMIT = 1200  # chars per request (keeps encoded bodies comfortably sized)


class TranslateError(RuntimeError):
    """Translation endpoint answered but returned nothing usable."""


def _chunks(text: str, limit: int = _CHUNK_LIMIT) -> list[str]:
    """Split text into <=limit pieces at paragraph/line/space boundaries."""
    if len(text) <= limit:
        return [text] if text else []
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(" "))
        if cut < limit // 3:  # no good boundary: hard cut
            cut = limit
        else:
            cut += 1  # keep the separator with the preceding piece
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        pieces.append(rest)
    return pieces


def _join_segments(payload: Any) -> str:
    """Google dt=t payload: [[[translated, source, ...], ...], ...] -> joined text."""
    try:
        segments = payload[0] or []
    except (TypeError, IndexError, KeyError) as exc:
        raise TranslateError(f"unexpected translate response: {type(payload).__name__}") from exc
    out = []
    for seg in segments:
        if isinstance(seg, (list, tuple)) and seg and isinstance(seg[0], str):
            out.append(seg[0])
    return "".join(out)


async def _translate_chunk(chunk: str, target: str, *, proxy: str | None,
                           timeout: float, transport: Any) -> str:
    params = {"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": chunk}
    async with httpx.AsyncClient(proxy=proxy, timeout=timeout, transport=transport,
                                 headers={"User-Agent": weibo.MOBILE_UA}) as client:
        resp = await client.post(GOOGLE_URL, data=params)
        resp.raise_for_status()
    translated = _join_segments(resp.json())
    if not translated.strip():
        raise TranslateError("empty translation result")
    return translated


async def translate_text(text: str, target: str, *, proxy: str | None = None,
                         timeout: float = 20, transport: Any = None) -> str:
    """Translate plain text to ``target`` (source auto-detected). Raises on failure."""
    if not text or not text.strip():
        return text
    parts = []
    for chunk in _chunks(text):
        parts.append(await _translate_chunk(chunk, target, proxy=proxy, timeout=timeout, transport=transport))
    return "".join(parts)


async def translate_html(html_text: str, target: str, *, proxy: str | None = None,
                         timeout: float = 20, transport: Any = None) -> str:
    """Translate the text nodes of Telegram HTML, preserving all tags/links exactly.

    Whitespace-only and letter-free (emoji/punctuation/digits) nodes are kept as-is.
    Raises on any failure so the caller can fall back to the original HTML.
    """
    if not html_text:
        return html_text
    tokens = weibo._TAG_TOKEN_RE.findall(html_text)
    out: list[str] = []
    for token in tokens:
        if token.startswith("<"):
            out.append(token)
            continue
        stripped = token.strip()
        if not stripped or not any(ch.isalpha() for ch in stripped):
            out.append(token)
            continue
        lead = token[:len(token) - len(token.lstrip())]
        trail = token[len(token.rstrip()):]
        translated = await translate_text(stripped, target, proxy=proxy, timeout=timeout, transport=transport)
        out.append(lead + translated + trail)
    return "".join(out)
