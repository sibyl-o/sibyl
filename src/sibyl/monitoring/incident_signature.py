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

# The canonical liveness set-key shape. `parse_liveness_signature` is its inverse,
# so the marker is defined once and shared by both directions.
_FAILED_UNITS_MARKER = "failed_units="
_LIVENESS_KEY_PREFIX = "unit liveness " + _FAILED_UNITS_MARKER
# Anchored form used to IDENTIFY a liveness signature_debug: the key must sit
# immediately after a `|` field separator, i.e. it must BE the templated reason —
# not merely appear somewhere inside free text. Exported as a LIKE pattern so the
# store's SQL filter and the parser can never drift apart.
_LIVENESS_SIG_ANCHOR = "|" + _LIVENESS_KEY_PREFIX
LIVENESS_SIG_LIKE = "%" + _LIVENESS_SIG_ANCHOR + "%"

# --- B-4 (2026-08-31): membership-free family keys for BOTH liveness shapes.
#
# The CRITICAL family above still forked one signature per DISTINCT failed-unit
# SET — membership churn (a unit joining/leaving the failing set) minted a fresh
# incident every audit run (the live 6-issue flood: #2044/#2043/#2034/#1987).
# The WARNING family (`unit liveness: N warning finding(s), ...`) carries no
# `.service` token at all, so it fell through the set-key rule entirely and
# forked on the volatile TIMER NAME via the generic volatile-token path instead
# (#2023/#2002/#1936). Both are now ONE incident per family, permanently: the
# family key is a fixed wildcard string that never varies with membership, and
# the full membership payload survives as `detail` for the occurrence record
# (coalescing groups, never drops — see `canonical_liveness`).
_LIVENESS_WILDCARD_TAIL = "*"
_LIVENESS_CRITICAL_KEY = _LIVENESS_KEY_PREFIX + _LIVENESS_WILDCARD_TAIL
# Anchored the same way `_LIVENESS_PREFIX_RE` is: the marker must sit right at
# the start of the reason so a message merely quoting "N warning finding(s)"
# elsewhere in free text (a digest/summary alert) is not misread as this shape.
_LIVENESS_WARNING_PREFIX_RE = re.compile(
    r"^\s*unit liveness:\s*\d+\s+warning finding\(s\)", re.IGNORECASE
)
_LIVENESS_WARNING_KEY_PREFIX = "unit liveness warnings="
_LIVENESS_WARNING_KEY = _LIVENESS_WARNING_KEY_PREFIX + _LIVENESS_WILDCARD_TAIL

# The paper-daemon watchdog's alert family ("Paper daemon(s) not active:
# unit=state, ..."). Same anchored-prefix discipline as unit liveness above —
# the rewrite is destructive, so it must fire only when the reason IS a
# watchdog alert, never when free text merely quotes one.
_PAPER_DAEMON_PREFIX_RE = re.compile(r"^\s*paper daemon\(s\) not active\b", re.IGNORECASE)
_PAPER_DAEMON_KEY_PREFIX = "paper daemons down: units="


def canonical_scope(entity: str | None) -> str:
    """Lowercase + trim an entity so `IBKR` and `ibkr` never fork a signature."""
    if entity is None:
        return ""
    return entity.strip().lower()


def canonical_liveness(reason: str) -> tuple[str, str] | None:
    """Membership-free ``(family_key, detail)`` for a unit-liveness alert.

    Two liveness alert shapes exist, and BOTH forked a signature per instance
    before B-4 (the live 6-issue flood):

    * CRITICAL — ``unit liveness failed_units=a.service,b.service,...`` — used
      to key on the sorted, deduped failed-unit SET, so a set that grows or
      shrinks (a unit joining/leaving the failing set) minted a fresh
      signature every audit run.
    * WARNING — ``unit liveness: N warning finding(s), ... timer NAME ...`` —
      carries no ``.service`` token at all, so it fell through the set-key
      rule entirely and forked on the volatile TIMER NAME via the generic
      volatile-token path instead.

    Both now return a FIXED wildcard ``family_key`` per family — stable across
    any membership churn — while ``detail`` carries the full membership
    payload (the failed-unit set, or the warning tail) for the occurrence
    record. The membership is never dropped, only moved out of the signature
    (coalescing groups, never drops).

    Returns None unless ``reason`` IS a unit-liveness alert. The CRITICAL
    rewrite discards every non-unit token when building ``detail``, so gating
    on more than "mentions a `.service`" matters here too — a message that
    merely MENTIONS one without being an actual unit-liveness alert must not
    be rewritten (panel review, #1544).
    """
    if not _LIVENESS_PREFIX_RE.match(reason):
        return None
    if _LIVENESS_WARNING_PREFIX_RE.match(reason):
        _, _, tail = reason.partition("unit liveness")
        return _LIVENESS_WARNING_KEY, tail.strip()
    services = _SERVICE_RE.findall(reason)
    if not services:
        return None
    uniq = sorted({svc.lower() for svc in services})
    return _LIVENESS_CRITICAL_KEY, _FAILED_UNITS_MARKER + ",".join(uniq)


def canonical_liveness_key(reason: str) -> str | None:
    """The family key alone — see :func:`canonical_liveness`."""
    result = canonical_liveness(reason)
    return result[0] if result is not None else None


def _canonicalize_paper_daemon_enumeration(reason: str) -> str | None:
    """Stable set key for a paper-daemon-watchdog alert, or None if not one.

    The watchdog embeds volatile per-unit STATES in its message
    (``sibyl-paper-mlb=activating`` vs ``=inactive`` vs ``=failed``), so the
    same down-condition forked a fresh signature per state transition — and a
    transient blip (a deploy-restart's ``activating``) minted a one-shot row
    whose signature no later alert ever matched: it could neither re-bump nor
    be found by anything, and recovery-paired types are TTL-excluded, so it
    leaked open forever (incident id 3501, diagnosed 2026-07-30). Key on the
    SORTED unit-name set only; the states stay in the human-facing message.
    """
    if not _PAPER_DAEMON_PREFIX_RE.match(reason):
        return None
    _, _, tail = reason.partition(":")
    units = sorted(
        {
            tok.split("=", 1)[0].strip().lower()
            for tok in tail.split(",")
            if tok.strip() and "=" in tok
        }
    )
    units = [u for u in units if u]
    if not units:
        return None
    return _PAPER_DAEMON_KEY_PREFIX + ",".join(units)


def parse_liveness_signature(signature_debug: str) -> tuple[str, frozenset[str]] | None:
    """Split a liveness ``signature_debug`` into (family, failed-unit set).

    Inverse of the CRITICAL branch of :func:`canonical_liveness`, so the
    supersede sweep can compare unit sets with no schema change — the set is
    already durably encoded in ``incidents.signature_debug``
    (``event_type|domain|entity|tmpl``).

    ``family`` is the ``event_type|domain|entity`` prefix. Unit sets are only
    comparable WITHIN one family: comparing across families would close a live
    incident on one domain/entity because an unrelated one elsewhere happened to
    list a superset.

    Anchored on ``"|" + prefix`` rather than a bare ``failed_units=`` substring.
    The loose form matched any incident whose free-text message merely QUOTED a
    liveness line (realistic: a digest/summary alert), parsed that text into
    real-looking unit names, and could then close it as ``superseded`` — hiding a
    genuine unrelated incident. ``event_type`` is a free-text AlertManager title
    under fail-open ingress, so this field is untrusted by construction.

    Returns None for anything unparseable, INCLUDING a marker with no units, and
    INCLUDING a wildcard tail (B-4: `canonical_liveness` now emits
    ``failed_units=*`` — a literal `*`, not a unit). None on those is
    load-bearing: an empty set is a subset of every other set (would supersede
    the whole family), and a wildcard parsed as the one-member set ``{"*"}``
    would compare a literal asterisk against real unit names. The family-key
    collapse already coalesces every row written after this fix onto one
    incident, so the sweep has nothing left to do for them; only pre-fix rows
    with a real set still parse here, and age out via the TTL sweep once
    superseded by nothing new.
    """
    if not signature_debug:
        return None
    idx = signature_debug.find(_LIVENESS_SIG_ANCHOR)
    if idx < 0:
        return None
    family = signature_debug[:idx]
    tail = signature_debug[idx + len(_LIVENESS_SIG_ANCHOR) :]
    if tail.strip() == _LIVENESS_WILDCARD_TAIL:
        return None
    units = {tok.strip().lower() for tok in tail.split(",") if tok.strip()}
    if not units:
        return None
    return family, frozenset(units)


def parse_failed_units(signature_debug: str) -> frozenset[str] | None:
    """The failed-unit set alone — see :func:`parse_liveness_signature`."""
    parsed = parse_liveness_signature(signature_debug)
    return parsed[1] if parsed else None


def template_reason(reason: str) -> str:
    """Replace volatile tokens with placeholders so recurrences collapse."""
    s = reason or ""
    # A unit-liveness alert (either family) is keyed on its membership-free
    # wildcard family key and returned AS-IS — deliberately BEFORE/instead of
    # the volatile-token rules, which would rewrite digit-bearing unit names
    # (`redis-6379.service` -> `redis-<n>.service`) and collapse two genuinely
    # distinct units, or fork on a WARNING alert's volatile timer name (B-4).
    liveness_key = canonical_liveness_key(s)
    if liveness_key is not None:
        return liveness_key
    # Paper-daemon watchdog alerts: same set-key treatment (volatile per-unit
    # states would fork signatures; see _canonicalize_paper_daemon_enumeration).
    paper_key = _canonicalize_paper_daemon_enumeration(s)
    if paper_key is not None:
        return paper_key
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
