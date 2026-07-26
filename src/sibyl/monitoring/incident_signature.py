"""Pure signature normalization for incident deduplication.

The signature is what "the same incident" means. Two alerts collapse to one
incident iff they share a signature. Volatile tokens (timestamps, magnitudes,
ids) are stripped so a recurrence with different numbers does NOT open a new
issue. Severity is deliberately NOT part of the signature (it's a label that
can escalate on the existing incident).
"""

from __future__ import annotations

import hashlib
import re

# Order matters: UUID before the generic hex rule, hex before the number rule.
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]+\b"
)
# Require at least one hex LETTER so pure-digit magnitudes (e.g. cents values
# >=8 digits) fall through to _NUM_RE and template identically to shorter ones.
_HEX_RE = re.compile(r"\b(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{8,}\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?\b")
_NUM_RE = re.compile(r"[-+]?\d[\d,]*\.?\d*%?")


def canonical_scope(entity: str | None) -> str:
    """Lowercase + trim an entity so `IBKR` and `ibkr` never fork a signature."""
    if entity is None:
        return ""
    return entity.strip().lower()


def template_reason(reason: str) -> str:
    """Replace volatile tokens with placeholders so recurrences collapse."""
    s = reason or ""
    s = _UUID_RE.sub("<id>", s)
    s = _TIME_RE.sub("<t>", s)
    s = _HEX_RE.sub("<id>", s)
    s = _NUM_RE.sub("<n>", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def compute_signature(
    event_type: str,
    domain: str | None,
    entity: str | None,
    reason: str,
) -> tuple[str, str]:
    """Return (signature_hash, signature_debug) for an incident."""
    dom = canonical_scope(domain)
    ent = canonical_scope(entity)
    tmpl = template_reason(reason)
    debug = f"{event_type}|{dom}|{ent}|{tmpl}"
    digest = hashlib.sha1(debug.encode("utf-8")).hexdigest()
    return digest, debug
