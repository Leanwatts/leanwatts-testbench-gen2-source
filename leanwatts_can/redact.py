"""Remove secrets from text before it is logged, bundled or sent. Standard library only.

Kept on purpose: operator names, serial numbers and work orders (a developer needs them).
Removed: the dashboard API key, X-API-Key and Authorization values, password-like fields, and any
long token-looking string. Registered secrets (the real key) are removed wherever they appear.
"""
from __future__ import annotations

import re
import threading

MASK = "***"
_secrets = set()
_lock = threading.Lock()

_HEADER = re.compile(r"(?i)(x-api-key|authorization|proxy-authorization|x-poll-secret|cookie|set-cookie)([\"']?\s*[:=]\s*[\"']?)"
                     r"(?:(bearer|basic|token)\s+)?[^\s,;\"'}\]]+")
_FIELD_NAMES = r"(?:password|passwd|pwd|passphrase|secret|client_secret|api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|poll_secret)"
# "password": "value"   password=value   password: value   (quoted values may contain spaces)
_JSON_FIELD = re.compile(r"(?i)([\"']" + _FIELD_NAMES + r"[\"']\s*:\s*)([\"'])(?:\\.|(?!\2).)*\2")
_PLAIN_FIELD = re.compile(r"(?i)(\b" + _FIELD_NAMES + r"\b\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&\"'}\]]+)")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_LONG = re.compile(r"(?<![A-Za-z0-9_\-+=])[A-Za-z0-9_\-+=]{32,}(?![A-Za-z0-9_\-+=])")
_PREFIXED = re.compile(r"\b(?:lw|sk|pk|ghp|gho|ghu|ghs|github_pat|xox[abp])[_\-][A-Za-z0-9_\-]{8,}")


def register_secret(value):
    """Remember a secret (for example the dashboard API key) so it is removed everywhere it appears."""
    if isinstance(value, str) and len(value.strip()) >= 6:
        with _lock:
            _secrets.add(value.strip())


def clear_secrets():
    with _lock:
        _secrets.clear()


def _long_token(match):
    text = match.group(0)
    if _UUID.fullmatch(text):
        return text
    if not any(c.isdigit() for c in text) and text.isalpha():
        return text  # a long plain word is not a key
    return MASK


def redact(text, secrets=()):
    """Return text with secrets removed. Never raises; non-strings are converted with str()."""
    if not isinstance(text, str):
        text = str(text)
    with _lock:
        known = sorted(_secrets | {s for s in secrets if isinstance(s, str) and len(s.strip()) >= 6}, key=len, reverse=True)
    for secret in known:
        text = text.replace(secret.strip(), MASK)
    text = _PEM.sub(MASK, text)
    text = _HEADER.sub(lambda m: m.group(1) + m.group(2) + (m.group(3) + " " if m.group(3) else "") + MASK, text)
    text = _BEARER.sub(lambda m: m.group(1) + " " + MASK, text)
    text = _JSON_FIELD.sub(lambda m: m.group(1) + m.group(2) + MASK + m.group(2), text)
    text = _PLAIN_FIELD.sub(lambda m: m.group(1) + MASK, text)
    text = _PREFIXED.sub(MASK, text)
    text = _LONG.sub(_long_token, text)
    return text


def redact_obj(value, secrets=()):
    """Redact every string inside nested dicts/lists; values under password-like keys are masked outright."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if isinstance(key, str) and re.fullmatch(r"(?i)" + _FIELD_NAMES, key):
                out[key] = MASK
            else:
                out[key] = redact_obj(item, secrets)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_obj(item, secrets) for item in value]
    if isinstance(value, str):
        return redact(value, secrets)
    return value
