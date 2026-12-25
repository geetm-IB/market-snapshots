"""Remove secrets from text before it is logged or stored. OpenDART takes its key in the URL (?crtfc_key=...), so an
HTTP error message ("... for url 'https://...?crtfc_key=...'") would otherwise carry the key into logs and source_health."""
from __future__ import annotations

import logging
import os
import re

_PARAM = re.compile(r"(?i)\b(crtfc_key|api_key|apikey|access_token|token|key)=([^&\s'\"<>]+)")
_ENV_SECRETS = ("OPENDART_API_KEY", "NEWS_REPO_TOKEN", "GEMINI_API_KEY")


def redact(text: str) -> str:
    out = _PARAM.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    for name in _ENV_SECRETS:                      # the literal value, wherever it appears
        val = os.environ.get(name)
        if val and len(val) >= 8:
            out = out.replace(val, f"<{name}>")
    return out


class RedactFilter(logging.Filter):
    """Applied to every handler: formats the message once, redacted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # never let logging fail
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        return True
