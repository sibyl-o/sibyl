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

# --- OPS 2026-07: per-instance identifiers that survived the volatile-token
# rules above and forked one incident-per-instance (the 48-issue flood).
#
# A Kalshi contract/event ticker (`kxmlbgame25jul27ladnym-lad`,
# `kxhighlax25jul27-b58`) has an ALPHABETIC core that _NUM_RE can't strip, so a
# breach on each contract minted a distinct signature. Collapse the whole
# `(contract: ...)` clause AND any inline `kx…` ticker to `<contract>` so the
# breach TYPE (not the instance) drives the signature. `kx`-anchored so broker
# names like `kraken`/`alpaca` are untouched.
_CONTRACT_CLAUSE_RE = re.compile(r"\(\s*contract\s*:\s*[^)]*\)", re.IGNORECASE)
_KALSHI_TICKER_RE = re.compile(r"\bkx[a-z0-9]+(?:-[a-z0-9]+)*\b", re.IGNORECASE)

# A systemd unit token, e.g. `sibyl-db-backup.service`. Used to canonicalize the
# "unit liveness" enumeration below.
_SERVICE_RE = re.compile(r"[A-Za-z0-9@._-]+\.service", re.IGNORECASE)

# The set-key rewrite below is DESTRUCTIVE (it discards all non-unit text), so it
# must fire ONLY on the unit-liveness alert family — anchored, not "mentions a
# .service anywhere". Gating on mere mention collapsed unrelated faults that
# happened to name the same unit into one incident (panel review, #1544).
_LIVENESS_PREFIX_RE = re.compile(r"^\s*unit liveness\b", re.IGNORECASE)

# The canonical liveness set-key shape. `parse_failed_units` is its inverse, so
# the marker is defined once and shared by both directions.
_FAILED_UNITS_MARKER = "failed_units="
_LIVENESS_KEY_PREFIX = "unit liveness " + _FAILED_UNITS_MARKER


def canonical_scope(entity: str | None) -> str:
    """Lowercase + trim an entity so `IBKR` and `ibkr` never fork a signature."""
    if entity is None:
        return ""
    return entity.strip().lower()


def _canonicalize_service_enumeration(reason: str) -> str | None:
    """Stable set key for a unit-liveness enumeration, or None if not one.

    The unit-liveness alert embeds the CURRENT set of failed systemd units as a
    free-text list whose order AND length change every audit run, so each run
    minted a fresh signature (10 issues for ~8 failed units — the growing-tail
    bug). Key purely on the SORTED, DEDUPED set of unit names so the same set in
    any order — and regardless of the leading finding-count — yields ONE
    signature.

    Returns None (leave the message alone) unless the reason IS a unit-liveness
    alert. This rewrite discards every non-unit token, so firing it on any
    message that merely MENTIONS a `.service` would collapse unrelated faults
    naming the same unit into one incident, hiding a genuine one.
    """
    if not _LIVENESS_PREFIX_RE.match(reason):
        return None
    services = _SERVICE_RE.findall(reason)
    if not services:
        return None
    uniq = sorted({svc.lower() for svc in services})
    return _LIVENESS_KEY_PREFIX + ",".join(uniq)


def parse_failed_units(signature_debug: str) -> frozenset[str] | None:
    """Recover the failed-unit SET from a canonicalized liveness signature.

    Inverse of :func:`_canonicalize_service_enumeration`, so the supersede sweep
    can compare unit sets across incidents with no schema change — the set is
    already durably encoded in ``incidents.signature_debug``.

    Returns None for anything that is not a parseable liveness signature,
    INCLUDING a marker with no units. That None is load-bearing: an empty set is
    a subset of every other set, so treating a malformed row as "empty" would
    supersede — and close — the entire liveness family.
    """
    if not signature_debug or _FAILED_UNITS_MARKER not in signature_debug:
        return None
    tail = signature_debug.split(_FAILED_UNITS_MARKER, 1)[1]
    units = {tok.strip().lower() for tok in tail.split(",") if tok.strip()}
    return frozenset(units) or None


def template_reason(reason: str) -> str:
    """Replace volatile tokens with placeholders so recurrences collapse."""
    s = reason or ""
    # A unit-liveness enumeration is keyed ONLY on its sorted failed-unit set and
    # returned AS-IS — deliberately BEFORE/instead of the volatile-token rules,
    # which would rewrite digit-bearing unit names (`redis-6379.service` ->
    # `redis-<n>.service`) and collapse two genuinely distinct units.
    liveness_key = _canonicalize_service_enumeration(s)
    if liveness_key is not None:
        return liveness_key
    # Instance-identifier collapses run BEFORE the volatile-token rules so the
    # raw contract slug is still intact to match.
    s = _CONTRACT_CLAUSE_RE.sub("(contract: <contract>)", s)
    s = _KALSHI_TICKER_RE.sub("<contract>", s)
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
