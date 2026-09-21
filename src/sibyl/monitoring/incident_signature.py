"""Pure signature normalization for incident deduplication.

The signature is what "the same incident" means. Two alerts collapse to one
incident iff they share a signature. Volatile tokens (timestamps, magnitudes,
ids) are stripped so a recurrence with different numbers does NOT open a new
issue. Severity is deliberately NOT part of the signature (it's a label that
can escalate on the existing incident).

SET MEMBERSHIP is stripped too, and for the same reason. An alert that
enumerates its members (failed units, drifted books, frozen books) named them
in the reason, and a member name is alphabetic, so no volatile-token rule could
reach it: one member joining a failing set minted a new signature — a new
GitHub issue — for what is one continuing incident. Every such family routes
through :func:`canonical_membership_free`, which moves the member list out of
the key and into ``detail``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable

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
#
# The wildcard tail is shared by EVERY membership-free family (the two liveness
# shapes above plus the ledger-drift and frozen-book shapes below), because
# there is one mechanism here, not one per family — see
# `_MEMBERSHIP_FREE_FAMILIES`.
_MEMBERSHIP_WILDCARD_TAIL = "*"
_LIVENESS_CRITICAL_KEY = _LIVENESS_KEY_PREFIX + _MEMBERSHIP_WILDCARD_TAIL
# Anchored the same way `_LIVENESS_PREFIX_RE` is: the marker must sit right at
# the start of the reason so a message merely quoting "N warning finding(s)"
# elsewhere in free text (a digest/summary alert) is not misread as this shape.
_LIVENESS_WARNING_PREFIX_RE = re.compile(
    r"^\s*unit liveness:\s*\d+\s+warning finding\(s\)", re.IGNORECASE
)
_LIVENESS_WARNING_KEY_PREFIX = "unit liveness warnings="
_LIVENESS_WARNING_KEY = _LIVENESS_WARNING_KEY_PREFIX + _MEMBERSHIP_WILDCARD_TAIL

# The paper-daemon watchdog's alert family ("Paper daemon(s) not active:
# unit=state, ..."). Same anchored-prefix discipline as unit liveness above —
# the rewrite is destructive, so it must fire only when the reason IS a
# watchdog alert, never when free text merely quotes one.
_PAPER_DAEMON_PREFIX_RE = re.compile(r"^\s*paper daemon\(s\) not active\b", re.IGNORECASE)
_PAPER_DAEMON_KEY_PREFIX = "paper daemons down: units="

# --- 2026-09-16: the same membership fork, measured on two more families.
#
# `scripts/paper_ledger_soak.py::_fire_webhook` enumerates the drifted BOOKS in
# its message, and `cli/__init__.py::_post_book_dormancy_alert` enumerates the
# frozen ones. A book name is alphabetic, so `_NUM_RE` cannot strip it and the
# generic volatile-token path preserved it — one book joining or leaving the
# failing set minted a brand-new signature, i.e. a brand-new GitHub issue, for
# what is one continuing incident. Measured over the live issue set
# (`gh issue list --label incident --state all`, 2026-09-16): the ledger_drift
# family is 7 issues across 6 distinct book sets, and the frozen-book family is
# 12 issues across 2 distinct book sets. Both are ONE incident each.
#
# `shadow` vs `CANONICAL` stays IN the key deliberately. Membership is the
# volatile part; the fold's MODE is not. While the fold is a shadow a mismatch
# means "the fold is not trusted yet" (warning); once
# SIBYL_PAPER_LEDGER_CANONICAL=1 the fold IS the money source-of-truth and a
# mismatch is a books-disagree fault (critical). Collapsing the two onto one key
# would coalesce a canonical mismatch onto a pre-existing shadow incident and
# hide the graduation.
_LEDGER_DRIFT_PREFIX_RE = re.compile(
    r"^\s*paper-ledger\s+(shadow|canonical)\s+fold\s+mismatch\s+on\s+\d+\s+book\(s\)\s*:",
    re.IGNORECASE,
)
# The book-name charset, defined ONCE and shared by both book-bearing families.
# They had two spellings in review and the ledger one was narrower: `mm-economics`
# matched only its `economics` tail, so a hyphenated book was silently truncated
# in `detail` and `mm-economics` + `fx-economics` collided onto one member name.
# Nothing in the live book set carries a hyphen today (every name under
# `data/paper_*_state.json` is `[a-z0-9_]`), so this is a latent defect rather
# than a live one — but `detail` IS the occurrence record an operator reads, and
# two regexes for one concept is how they drift.
_BOOK_NAME_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"

# A book name immediately followed by its `(Δcash=…,Δreal=…)` clause. Anchored
# on the paren rather than on `,` because the deltas themselves contain commas.
_LEDGER_BOOK_RE = re.compile(rf"({_BOOK_NAME_PATTERN})\s*\(")
_LEDGER_DRIFT_KEY_TEMPLATE = "paper-ledger {mode} fold mismatch books="
_LEDGER_DRIFT_DETAIL_MARKER = "books="

# `N paper book(s) FROZEN (no equity movement in Wd):` followed by one
# `- <book>: …` line per frozen book. Anchored the same way every destructive
# rewrite in this module is: the reason must BE the dormancy alert, never merely
# quote one.
_FROZEN_BOOKS_PREFIX_RE = re.compile(r"^\s*\d+\s+paper book\(s\)\s+frozen\b", re.IGNORECASE)
_FROZEN_BOOK_LINE_RE = re.compile(rf"^\s*-\s*({_BOOK_NAME_PATTERN})\s*:", re.MULTILINE)
_FROZEN_BOOKS_KEY = "paper books frozen=" + _MEMBERSHIP_WILDCARD_TAIL
_FROZEN_BOOKS_DETAIL_MARKER = "frozen_books="


def canonical_scope(entity: str | None) -> str:
    """Lowercase + trim an entity so `IBKR` and `ibkr` never fork a signature."""
    if entity is None:
        return ""
    return entity.strip().lower()


def _liveness_warning_family(reason: str) -> tuple[str, str] | None:
    """WARNING liveness: ``unit liveness: N warning finding(s), ... timer NAME``.

    Carries no ``.service`` token at all, so before B-4 it fell through the
    set-key rule entirely and forked on the volatile TIMER NAME via the
    generic volatile-token path (#2023/#2002/#1936).
    """
    _, _, tail = reason.partition("unit liveness")
    return _LIVENESS_WARNING_KEY, tail.strip()


def _liveness_critical_family(reason: str) -> tuple[str, str] | None:
    """CRITICAL liveness: ``unit liveness failed_units=a.service,b.service,…``.

    Used to key on the sorted, deduped failed-unit SET, so a set that grows or
    shrinks minted a fresh signature every audit run (#2044/#2043/#2034/#1987).

    Returns None when the reason carries no ``.service`` token at all — the
    rewrite discards every non-unit token when building ``detail``, so a
    message that claims the prefix but enumerates nothing must fall through to
    the generic volatile-token path rather than collapse onto the family.
    """
    services = _SERVICE_RE.findall(reason)
    if not services:
        return None
    uniq = sorted({svc.lower() for svc in services})
    return _LIVENESS_CRITICAL_KEY, _FAILED_UNITS_MARKER + ",".join(uniq)


def _ledger_drift_family(reason: str) -> tuple[str, str] | None:
    """Paper-ledger fold mismatch: the drifted BOOK set leaves the signature.

    The mode (``shadow`` / ``canonical``) stays in the key on purpose; only the
    book membership is wildcarded. See ``_LEDGER_DRIFT_PREFIX_RE``.
    """
    match = _LEDGER_DRIFT_PREFIX_RE.match(reason)
    if match is None:
        return None
    books = sorted({b.lower() for b in _LEDGER_BOOK_RE.findall(reason[match.end() :])})
    if not books:
        return None
    key = _LEDGER_DRIFT_KEY_TEMPLATE.format(mode=match.group(1).lower())
    return key + _MEMBERSHIP_WILDCARD_TAIL, _LEDGER_DRIFT_DETAIL_MARKER + ",".join(books)


def _frozen_books_family(reason: str) -> tuple[str, str] | None:
    """Paper-book dormancy: the frozen BOOK set leaves the signature.

    Self-gating on its own prefix, like ``_ledger_drift_family``, and not only
    because the dispatch table already gated it. The line rule is just "any
    ``- name:`` bullet", so a direct caller — a refactor, a second dispatch
    site — would otherwise get ``paper books frozen=*`` back for any text with
    markdown bullets (panel review, 2026-09-16). Its sibling could not drift
    that way because it needs the prefix match object for the fold's mode; this
    one had no such reason to re-check, which is exactly why it should.
    """
    if not _FROZEN_BOOKS_PREFIX_RE.match(reason):
        return None
    books = sorted({b.lower() for b in _FROZEN_BOOK_LINE_RE.findall(reason)})
    if not books:
        return None
    return _FROZEN_BOOKS_KEY, _FROZEN_BOOKS_DETAIL_MARKER + ",".join(books)


# ONE mechanism, one entry per family — not one mechanism per family.
#
# First match wins, so a NARROWER prefix must be listed before the broader one
# it sits inside: `_LIVENESS_WARNING_PREFIX_RE` (``unit liveness: N warning
# finding(s)``) is strictly contained in `_LIVENESS_PREFIX_RE` (``unit
# liveness``), and listing it first reproduces the nested if/else this table
# replaced, branch for branch.
#
# A handler returning None means "prefix matched but this is not actually an
# alert of this family" — the caller falls through to the generic
# volatile-token path rather than collapsing onto a family key. That is
# load-bearing: every rewrite here is DESTRUCTIVE (it discards all non-member
# text), so a message that merely LOOKS like one of these must not be swallowed
# (panel review, #1544).
_MEMBERSHIP_FREE_FAMILIES: tuple[
    tuple[re.Pattern[str], Callable[[str], tuple[str, str] | None]], ...
] = (
    (_LIVENESS_WARNING_PREFIX_RE, _liveness_warning_family),
    (_LIVENESS_PREFIX_RE, _liveness_critical_family),
    (_LEDGER_DRIFT_PREFIX_RE, _ledger_drift_family),
    (_FROZEN_BOOKS_PREFIX_RE, _frozen_books_family),
)

_LIVENESS_FAMILY_KEYS = frozenset({_LIVENESS_CRITICAL_KEY, _LIVENESS_WARNING_KEY})


def canonical_membership_free(reason: str) -> tuple[str, str] | None:
    """Membership-free ``(family_key, detail)`` for a set-enumerating alert.

    Some alert families name their MEMBERS in the message: the failed units of
    a liveness sweep, the drifted books of a paper-ledger fold, the frozen
    books of a dormancy scan. Member names are alphabetic, so the volatile-token
    rules in :func:`template_reason` cannot strip them, and one member joining
    or leaving the set minted a fresh signature — a fresh GitHub issue — for
    what is one continuing incident.

    Every such family returns a FIXED ``family_key`` that never varies with
    membership, while ``detail`` carries the full member set for the occurrence
    record. The membership is never dropped, only moved out of the signature
    (coalescing groups, never drops). The raw message is separately persisted in
    ``incidents.payload`` and rendered as the issue's *Observed values* section,
    so nothing an operator needs leaves the issue.

    Returns None for anything that is not one of these families.
    """
    for prefix_re, family in _MEMBERSHIP_FREE_FAMILIES:
        if prefix_re.match(reason):
            return family(reason)
    return None


def canonical_liveness(reason: str) -> tuple[str, str] | None:
    """The unit-liveness view of :func:`canonical_membership_free`.

    Kept as its own name because the liveness families are the only ones whose
    signature shape has an INVERSE (:func:`parse_liveness_signature`, which the
    supersede sweep drives) — a caller asking "is this a liveness alert?" must
    not be answered "yes" by a ledger-drift or frozen-book alert.

    Returns None unless ``reason`` IS a unit-liveness alert.
    """
    result = canonical_membership_free(reason)
    if result is None or result[0] not in _LIVENESS_FAMILY_KEYS:
        return None
    return result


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
    if tail.strip() == _MEMBERSHIP_WILDCARD_TAIL:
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
    # A set-enumerating alert (unit liveness, either family; paper-ledger fold
    # mismatch; paper-book dormancy) is keyed on its membership-free wildcard
    # family key and returned AS-IS — deliberately BEFORE/instead of the
    # volatile-token rules, which would rewrite digit-bearing member names
    # (`redis-6379.service` -> `redis-<n>.service`, `equities_252d` ->
    # `equities_<n>d`) and collapse two genuinely distinct members, or fork on
    # a WARNING alert's volatile timer name (B-4).
    membership = canonical_membership_free(s)
    if membership is not None:
        return membership[0]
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
