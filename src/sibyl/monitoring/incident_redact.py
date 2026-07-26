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
    # Prefix-tolerant keyword rule: plain \b before the keyword misses
    # AWS_SECRET_ACCESS_KEY=... / GITHUB_TOKEN=... where an underscore blocks
    # the word boundary. The leading/trailing [A-Za-z0-9_]* absorbs any
    # SCREAMING_SNAKE prefix/suffix so the whole assignment gets redacted.
    re.compile(
        r"(?i)[A-Za-z0-9_]*(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|"
        r"passphrase|credential|bearer)[A-Za-z0-9_]*\s*[:=]\s*\S+"
    ),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?:/Users|/home)/[^\s'\"]+"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),  # long hex (keys/hashes), not sig marker
    # Authorization-header form ("Bearer <tok>") has a SPACE, not [:=], so the
    # keyword rule above doesn't catch it.
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    # High-entropy base64/token catch-all — catches a raw 40-char AWS secret
    # or bare token with no recognizable prefix. Financial figures (prices,
    # percentages, tickers, P&L) don't form 40-char contiguous alnum runs, so
    # they survive.
    re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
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
