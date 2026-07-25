"""Redact secrets/PII before any off-box (GitHub) write. Pure. Under-redaction
is the graver risk here, so patterns lean broad on token/key SHAPES — but prices,
percentages, tickers, and P&L must survive (triage needs them)."""

from __future__ import annotations

import re

_RED = "[redacted]"
_PATTERNS = [
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password|passphrase|bearer)\b\s*[:=]\s*\S+"),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?:/Users|/home)/[^\s'\"]+"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),  # long hex (keys/hashes), not sig marker
]


def redact(text: str) -> str:
    """Redact secrets and PII from text.

    Args:
        text: Text to redact

    Returns:
        Text with secrets/PII replaced with [redacted]
    """
    if not text:
        return text
    out = text
    for pat in _PATTERNS:
        out = pat.sub(_RED, out)
    return out
