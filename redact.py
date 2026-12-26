"""Redaction helpers: keep bot tokens, API hashes, Mongo URIs and proxy passwords out of logs."""
import re

_PATTERNS = [
    # Telegram bot token: 123456789:AA... (digits:secret)
    (re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}"), "<redacted-token>"),
    # Mongo URIs including credentials
    (re.compile(r"mongodb(?:\+srv)?://[^\s'\"<>]+"), "<redacted-mongo-uri>"),
    # scheme://user:password@host for http/socks proxies
    (re.compile(r"((?:https?|socks4a?|socks5h?)://)[^\s/@'\"]+:[^\s/@'\"]+@"), r"\1<redacted>@"),
    # Weibo session cookies (WEIBO_COOKIE is a login credential)
    (re.compile(r"\b(SUBP?|XSRF-TOKEN)=[^;\s,'\"]+"), r"\1=<redacted>"),
    # generic key=value secrets
    (re.compile(r"(?i)(password|passwd|api_hash|secret|token)([=:]\s*)[^\s,'\"&]+"), r"\1\2<redacted>"),
]


def redact(text: object, extra_secrets: tuple[str, ...] = ()) -> str:
    out = str(text)
    for secret in extra_secrets:
        if secret:
            out = out.replace(secret, "<redacted>")
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_proxy(proxy_url: str) -> str:
    """Return the proxy URL with credentials removed, safe for logs."""
    return redact(proxy_url)
