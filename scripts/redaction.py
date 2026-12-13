"""Shared terminal, stream and diagnostic redaction for native and WSL processes."""
from __future__ import annotations

import os
import re
from typing import Any

_URL_CREDENTIALS_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s]+)@")
_SENSITIVE_KV_TEXT_RE = re.compile(
    r"\b((?:[A-Za-z0-9_]*?(?:PROXY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS|API_KEY|AUTH)[A-Za-z0-9_]*)|(?:HTTP|HTTPS|ALL|NO|FTP)_PROXY)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'`,;]+)",
    re.IGNORECASE,
)

_PROXY_ENV_KEYS = (
    "AGY_DOCKER_HTTP_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
)


def configured_proxy_bytes() -> list[bytes]:
    """Return configured proxy env values as deduplicated UTF-8 byte strings, longest first."""
    vals: list[bytes] = []
    seen: set[bytes] = set()
    for key in _PROXY_ENV_KEYS:
        raw = str(os.environ.get(key) or "").strip()
        if raw:
            b = raw.encode("utf-8", errors="ignore")
            if b and b not in seen:
                seen.add(b)
                vals.append(b)
    vals.sort(key=len, reverse=True)
    return vals


class StreamingByteRedactor:
    """Incrementally redact proxy credentials and assignments across arbitrary frame/event boundaries."""

    _MAX_HOLD_BYTES = 2048
    _URL_SCHEME_PREFIXES = (
        b"http://",
        b"https://",
        b"socks4://",
        b"socks4a://",
        b"socks5://",
        b"socks5h://",
        b"ftp://",
    )
    _PROXY_KV_KEYS_BYTES = (
        b"AGY_DOCKER_HTTP_PROXY",
        b"HTTP_PROXY",
        b"HTTPS_PROXY",
        b"ALL_PROXY",
        b"NO_PROXY",
        b"FTP_PROXY",
    )
    _TRUNC_DELIMS = frozenset(b" \t\r\n\x0b\x0c\x22\x27\x5c<>,;{}[]" + bytes(range(0x20)) + b"\x7f")
    _SCHEME_URL_CREDS_RE = re.compile(
        rb"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s\x00-\x1f\x7f\"'\\<>]+)@"
    )
    _TRUNCATED_URL_CREDS_RE = re.compile(
        rb"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s\x00-\x1f\x7f\"'\\<>\[\]:]+):([^\s\x00-\x1f\x7f\"'\\<>/@]*)(?=$|[\s\x00-\x1f\x7f\"'\\<>,;{}\[\]])"
    )
    _PROXY_KV_RE = re.compile(
        rb"\b((?:AGY_DOCKER_HTTP|HTTP|HTTPS|ALL|NO|FTP)_PROXY)\s*=\s*(?:\\\"(?:[^\"\\\r\n\x00-\x1f]|\\[^\"])*\\\"|\"[^\r\n\x00-\x1f\"]*\"|'[^'\r\n\x00-\x1f]*'|[^\s\"'`,;\\{}\[\]\x00-\x1f\x7f]+)",
        re.IGNORECASE,
    )
    _TAIL_URL_START_RE = re.compile(
        rb"[A-Za-z][A-Za-z0-9+.-]*:(?:/{0,2}|//[^/@\s\x00-\x1f\x7f\"'\\<>]*)$"
    )
    _TAIL_PROXY_KV_RE = re.compile(
        rb"(?:^|(?<=[^A-Za-z0-9_]))(?:AGY_DOCKER_HTTP|HTTP|HTTPS|ALL|NO|FTP)_PROXY(?:\s*|\s*=\s*(?:\\$|\\\"(?:[^\"\\\r\n\x00-\x1f]|\\[^\"])*\\?$|\"[^\r\n\x00-\x1f\"]*$|'[^'\r\n\x00-\x1f]*$|[^\s\"'`,;\\{}\[\]\x00-\x1f\x7f]*))$",
        re.IGNORECASE,
    )

    def __init__(self, extra_secrets: list[bytes] | None = None) -> None:
        self._pending = b""
        self._extra_secrets = [s for s in (extra_secrets or []) if s]

    def _secrets(self) -> list[bytes]:
        vals = list(configured_proxy_bytes())
        for s in self._extra_secrets:
            if s not in vals:
                vals.append(s)
        vals.sort(key=len, reverse=True)
        return vals

    @classmethod
    def redact_truncated_bytes(cls, data: bytes, secrets: list[bytes]) -> bytes:
        """Scrub incomplete scheme://user:pass tails and configured secret prefixes before EOF/delimiters."""
        if not data:
            return b""
        out = data

        def _redact_trunc_url(match: re.Match[bytes]) -> bytes:
            scheme, pw_or_port = match.group(1), match.group(3)
            full = match.group(0)
            is_port_digits = pw_or_port.isdigit() and 1 <= len(pw_or_port) <= 5
            if pw_or_port and is_port_digits:
                full_low = full.lower()
                if not any(
                    sec.lower().startswith(full_low + b"@")
                    or (b"@" not in sec and sec.lower().startswith(full_low))
                    for sec in secrets
                ):
                    return full
            return scheme + b"<redacted>"

        out = cls._TRUNCATED_URL_CREDS_RE.sub(_redact_trunc_url, out)
        if not secrets or b"://" not in out:
            return out

        delims = cls._TRUNC_DELIMS
        for sec in secrets:
            scheme_pos = sec.find(b"://")
            if scheme_pos <= 0:
                continue
            cred_start = scheme_pos + 3
            at_pos = sec.find(b"@", cred_start)
            end_limit = at_pos if at_pos != -1 else len(sec)
            tail_secret = sec[cred_start:end_limit]
            if not tail_secret:
                continue
            scheme_low = sec[:cred_start].lower()
            pos = 0
            low_out = out.lower()
            while True:
                idx = low_out.find(scheme_low, pos)
                if idx < 0:
                    break
                val_start = idx + cred_start
                j = val_start
                n = len(out)
                while j < n and out[j] not in delims:
                    j += 1
                token = out[val_start:j]
                if token and tail_secret.startswith(token):
                    repl = out[idx:val_start] + b"<redacted>"
                    out = out[:idx] + repl + out[j:]
                    low_out = out.lower()
                    pos = idx + len(repl)
                else:
                    pos = val_start
        return out

    @classmethod
    def redact_complete_bytes(cls, data: bytes, secrets: list[bytes]) -> bytes:
        if not data:
            return b""
        out = data
        for sec in secrets:
            if sec in out:
                out = out.replace(sec, b"<redacted>")
        out = cls._SCHEME_URL_CREDS_RE.sub(rb"\1<redacted>@", out)
        out = cls._PROXY_KV_RE.sub(rb"\1=<redacted>", out)
        out = cls.redact_truncated_bytes(out, secrets)
        return out

    def _redact_complete(self, data: bytes, secrets: list[bytes]) -> bytes:
        return self.redact_complete_bytes(data, secrets)

    def _find_hold_index(self, buf: bytes, secrets: list[bytes]) -> int:
        hold = len(buf)
        m_url = self._TAIL_URL_START_RE.search(buf)
        if m_url:
            hold = min(hold, m_url.start())
        m_kv = self._TAIL_PROXY_KV_RE.search(buf)
        if m_kv:
            hold = min(hold, m_kv.start())

        low_tail = buf[-10:].lower()
        for scheme in self._URL_SCHEME_PREFIXES:
            max_k = min(len(low_tail), len(scheme) - 1)
            for k in range(max_k, 0, -1):
                if low_tail.endswith(scheme[:k]):
                    hold = min(hold, len(buf) - k)
                    break

        upper_tail = buf[-21:].upper()
        for key in self._PROXY_KV_KEYS_BYTES:
            max_k = min(len(upper_tail), len(key))
            for k in range(max_k, 0, -1):
                if upper_tail.endswith(key[:k]):
                    start = len(buf) - k
                    if start == 0 or not (
                        48 <= buf[start - 1] <= 57
                        or 65 <= buf[start - 1] <= 90
                        or 97 <= buf[start - 1] <= 122
                        or buf[start - 1] == 95
                    ):
                        hold = min(hold, start)
                        break

        for sec in secrets:
            max_k = min(len(buf), len(sec) - 1)
            for k in range(max_k, 0, -1):
                if buf.endswith(sec[:k]):
                    hold = min(hold, len(buf) - k)
                    break

        if len(buf) - hold > self._MAX_HOLD_BYTES:
            hold = len(buf) - self._MAX_HOLD_BYTES
            for _ in range(3):
                if hold > 0 and hold < len(buf) and (buf[hold] & 0xC0) == 0x80:
                    hold -= 1
                else:
                    break
        return hold

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        buf = self._pending + chunk
        secrets = self._secrets()
        hold_idx = self._find_hold_index(buf, secrets)
        emit = buf[:hold_idx]
        self._pending = buf[hold_idx:]
        return self._redact_complete(emit, secrets)

    def flush(self) -> bytes:
        if not self._pending:
            return b""
        buf = self._pending
        self._pending = b""
        return self._redact_complete(buf, self._secrets())

    def feed_text(self, text: str) -> str:
        if not text:
            return ""
        return self.feed(text.encode("utf-8", errors="replace")).decode("utf-8", errors="replace")

    def flush_text(self) -> str:
        return self.flush().decode("utf-8", errors="replace")


def redact_text(text: Any) -> str:
    """Redact proxy URLs, URL credentials, and sensitive env assignments from diagnostic text."""
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    cleaned = raw
    for env_key in _PROXY_ENV_KEYS:
        env_val = str(os.environ.get(env_key) or "").strip()
        if env_val:
            cleaned = cleaned.replace(env_val, "<redacted>")
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1<redacted>@", cleaned)
    cleaned = _SENSITIVE_KV_TEXT_RE.sub(lambda m: f"{m.group(1)}=<redacted>", cleaned)
    cleaned = StreamingByteRedactor.redact_truncated_bytes(
        cleaned.encode("utf-8", errors="replace"),
        configured_proxy_bytes(),
    ).decode("utf-8", errors="replace")
    return cleaned
