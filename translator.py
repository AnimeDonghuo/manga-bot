"""Post-text translation (owner-chosen language via /tra).

Uses three free, keyless endpoints, in order:
1. Google Translate public endpoint (``translate_a/single``, POST then GET retry).
2. Microsoft Edge translator (``api-edge.cognitive.microsofttranslator.com``; the auth
   token is fetched keylessly from ``edge.microsoft.com/translate/auth``).
3. MyMemory (``api.mymemory.translated.net``) as last fallback.

Multiple providers matter in production: Google rate-limits shared datacenter IPs
(Koyeb) and MyMemory's anonymous quota is per-IP, so either can be exhausted while
the others still work. Successful chunk translations are cached in-process so
repeated strings (e.g. account names on every post) cost no requests.

Both were verified live against this response parsing. Translation is best-effort:
if every route fails, the caller falls back to the original text, so a post is
never lost because translation was unreachable.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from typing import Any

import httpx

import weibo

log = logging.getLogger("translator")

GOOGLE_URL = "https://translate.googleapis.com/translate_a/single"
EDGE_AUTH_URL = "https://edge.microsoft.com/translate/auth"
EDGE_URL = "https://api-edge.cognitive.microsofttranslator.com/translate"
MYMEMORY_URL = "https://api.mymemory.translated.net/get"

_EDGE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_EDGE_FROM = {"zh": "zh-Hans", "en": "en", "ja": "ja", "ko": "ko", "ru": "ru",
              "hi": "hi", "ar": "ar", "de": "de", "fr": "fr", "es": "es",
              "it": "it", "pt": "pt"}
_EDGE_TOKEN: dict[str, Any] = {"token": "", "exp": 0.0}
_CACHE: dict[tuple[str, str], str] = {}  # (chunk, target) -> translation; real calls only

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

_CHUNK_LIMIT = 1200  # chars per Google request
_MYMEMORY_CHUNK = 450  # MyMemory caps q at ~500 chars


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


def _detect_source(text: str) -> str:
    """Best-effort source language by script (only used for the MyMemory fallback,
    which needs an explicit source; Google auto-detects)."""
    for ch in text:
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF:
            return "ja"
        if 0xAC00 <= o <= 0xD7AF:
            return "ko"
        if 0x0400 <= o <= 0x04FF:
            return "ru"
        if 0x0600 <= o <= 0x06FF:
            return "ar"
        if 0x0900 <= o <= 0x097F:
            return "hi"
        if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            return "zh"
    return "en"


async def _google_chunk(chunk: str, target: str, *, proxy: str | None,
                        timeout: float, transport: Any) -> str:
    params = {"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": chunk}
    last_exc: Exception | None = None
    async with httpx.AsyncClient(proxy=proxy, timeout=timeout, transport=transport,
                                 headers={"User-Agent": weibo.MOBILE_UA}) as client:
        for use_post in (True, False):  # POST avoids URL-length limits; GET is the classic path
            try:
                resp = await (client.post(GOOGLE_URL, data=params) if use_post
                              else client.get(GOOGLE_URL, params=params))
                resp.raise_for_status()
                translated = _join_segments(resp.json())
                if translated.strip():
                    return translated
                last_exc = TranslateError("empty translation result")
            except Exception as exc:  # noqa: BLE001 - try the other method, then caller falls back
                last_exc = exc
    raise last_exc if last_exc is not None else TranslateError("google translate failed")


async def _mymemory_chunk(chunk: str, target: str, *, proxy: str | None,
                          timeout: float, transport: Any) -> str:
    source = _detect_source(chunk)
    if source == target:
        return chunk  # already in the target language
    params = {"q": chunk, "langpair": f"{source}|{target}"}
    async with httpx.AsyncClient(proxy=proxy, timeout=timeout, transport=transport,
                                 headers={"User-Agent": weibo.MOBILE_UA}) as client:
        resp = await client.get(MYMEMORY_URL, params=params)
        resp.raise_for_status()
    payload = resp.json()
    details = str(payload.get("responseDetails") or "")
    if payload.get("responseStatus") != 200:
        raise TranslateError(f"mymemory status {payload.get('responseStatus')}: {details[:120]}")
    text = str((payload.get("responseData") or {}).get("translatedText") or "").strip()
    if not text or "MYMEMORY WARNING" in text.upper() or "QUOTA" in details.upper():
        raise TranslateError("mymemory quota exceeded or empty result")
    return text


def _jwt_exp(token: str) -> float:
    try:
        segment = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        return float(payload.get("exp") or 0)
    except Exception:  # noqa: BLE001 - unknown expiry: caller uses a conservative default
        return 0.0


async def _edge_token(proxy: str | None, timeout: float, transport: Any) -> str:
    """Keyless Edge translator auth token (cached ~9 min for real calls)."""
    now = time.time()
    if transport is None and _EDGE_TOKEN["token"] and float(_EDGE_TOKEN["exp"]) > now + 60:
        return str(_EDGE_TOKEN["token"])
    async with httpx.AsyncClient(proxy=proxy, timeout=timeout, transport=transport,
                                 headers={"User-Agent": _EDGE_UA}) as client:
        resp = await client.get(EDGE_AUTH_URL)
        resp.raise_for_status()
    token = resp.text.strip()
    if "." not in token or len(token) < 50:
        raise TranslateError("edge auth returned no usable token")
    exp = _jwt_exp(token) or (now + 480)
    if transport is None:
        _EDGE_TOKEN.update(token=token, exp=min(exp, now + 540))
    return token


async def _edge_chunk(chunk: str, target: str, *, proxy: str | None,
                      timeout: float, transport: Any) -> str:
    source = _detect_source(chunk)
    if source == target:
        return chunk  # already in the target language
    token = await _edge_token(proxy, timeout, transport)
    params = {"api-version": "3.0", "from": _EDGE_FROM.get(source, source), "to": target}
    async with httpx.AsyncClient(proxy=proxy, timeout=timeout, transport=transport,
                                 headers={"User-Agent": _EDGE_UA,
                                          "Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"}) as client:
        resp = await client.post(EDGE_URL, params=params, json=[{"Text": chunk}])
        resp.raise_for_status()
    try:
        text = str(resp.json()[0]["translations"][0]["text"])
    except (TypeError, KeyError, IndexError) as exc:
        raise TranslateError("unexpected edge translate response") from exc
    if not text.strip():
        raise TranslateError("edge translate returned empty text")
    return text


async def _translate_chunk(chunk: str, target: str, *, proxy: str | None,
                           timeout: float, transport: Any) -> str:
    cache_key = (chunk, target)
    if transport is None and cache_key in _CACHE:
        return _CACHE[cache_key]
    try:
        result = await _google_chunk(chunk, target, proxy=proxy, timeout=timeout, transport=transport)
    except Exception as google_exc:  # noqa: BLE001
        log.warning("google translate failed (%s); trying edge fallback", type(google_exc).__name__)
        try:
            result = await _edge_chunk(chunk, target, proxy=proxy, timeout=timeout, transport=transport)
        except Exception as edge_exc:  # noqa: BLE001
            log.warning("edge translate failed (%s); trying mymemory fallback", type(edge_exc).__name__)
            parts = []
            for sub in _chunks(chunk, limit=_MYMEMORY_CHUNK):
                parts.append(await _mymemory_chunk(sub, target, proxy=proxy,
                                                   timeout=timeout, transport=transport))
            result = "".join(parts)
    if transport is None:
        if len(_CACHE) >= 1024:
            _CACHE.clear()
        _CACHE[cache_key] = result
    return result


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
