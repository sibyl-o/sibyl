"""B-7 delivery: scan cursor, row serialization, parse-failure classification.

The pieces of the collector that do not depend on where rows are stored or how
they are delivered. :mod:`sibyl.monitoring.verdict_ledger` turns an artifact
into a :class:`~sibyl.monitoring.verdict_ledger.Verdict`; this module decides
*when* to look and *how to survive a restart*.

**Polling, not inotify.** inotify misses every event that happens while the
collector is down, and a verdict missed during a restart is exactly the loss
this component exists to prevent. A timer plus a durable cursor is recoverable:
the full rescan on start re-reads everything and the cursor keeps it from
re-notifying.

**Parse failure is stability-dependent**, and conflating the two cases breaks it
in one direction or the other. A malformed parse on a file whose size or mtime
is still moving means the collector raced the writer — retry. The same failure
on a file that has been unchanged past a threshold is a genuinely corrupt
artifact — alarm, because skipping it silently means it sits there forever and
the verdict is lost with no trace.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Literal

from sibyl.monitoring.verdict_ledger import Verdict

#: A parse failure means one of these. Never "skip".
ParseDecision = Literal["retry", "alarm"]

#: Default quiet period before an unparseable file is believed to be genuinely
#: malformed rather than mid-write.
DEFAULT_STABLE_SECONDS = 30.0


def verdict_to_row(v: Verdict) -> dict[str, Any]:
    """Serialize a verdict for the append-only ledger.

    Carries **no delivery field**. An earlier design said "row + ``notified_at``
    in one write — the ledger IS the outbox", and taking that literally puts a
    mutable column on a file that can only be appended to. The intent survives
    as events: appending the verdict IS the outbox entry, and delivery is a
    LATER append to a separate ack log. Un-acked is then a fold, not an UPDATE
    (see :func:`unacked`).
    """
    return asdict(v)


def row_to_verdict(row: dict[str, Any]) -> Verdict:
    """Inverse of :func:`verdict_to_row`."""
    fields = {k: val for k, val in row.items() if k in Verdict.__dataclass_fields__}
    return Verdict(**fields)


def ack_key(v: Verdict) -> tuple[str, str, str, str]:
    """Delivery identity: lineage **plus content**.

    Content is part of the key on purpose. Same lineage with different bytes is
    a *revision* of a verdict, which :func:`sibyl.monitoring.verdict_ledger.ingest`
    reports as a ``conflict`` — and a conflict must always be delivered, because
    a changed verdict under identical provenance is research-critical.
    """
    return (v.run, v.attempt, v.kind, v.content_sha256)


def unacked(verdicts: list[Verdict], *, acks: set[tuple[str, str, str, str]]) -> list[Verdict]:
    """Verdicts still owed a delivery, computed by folding two append-only logs.

    The ordering that makes this safe without a transaction::

        append verdict -> fsync -> send -> on 2xx: append ack -> fsync

    A crash at any point leaves either an un-acked row (redelivered next tick —
    a duplicate send, which is the safe direction) or an acked row (done). An
    ack with no verdict behind it is unreachable, because the send is driven
    from the row that was already durable.
    """
    return [v for v in verdicts if ack_key(v) not in acks]


def classify_parse_failure(
    *,
    seen_size: int,
    seen_mtime: float,
    now_size: int,
    now_mtime: float,
    now: float,
    stable_seconds: float = DEFAULT_STABLE_SECONDS,
) -> ParseDecision:
    """Decide whether an unparseable artifact is mid-write or malformed.

    Returns ``"retry"`` while the file is still changing, or has settled only
    recently; ``"alarm"`` once it has been byte-stable for *stable_seconds*.
    There is deliberately no ``"skip"`` — a corrupt verdict that is quietly
    passed over is indistinguishable from one that never arrived.
    """
    if (now_size, now_mtime) != (seen_size, seen_mtime):
        return "retry"  # still moving: the writer has not finished
    if now - now_mtime < stable_seconds:
        return "retry"  # settled, but not yet long enough to trust
    return "alarm"


# ─────────────────────────────────────────────────────────────────────────────
# ScanCursor was REMOVED on 2026-08-26. It is not coming back in a stat-based
# form; the reason is a measurement, not a preference.
#
# The idea was to skip re-reading an artifact whose stat was unchanged, saving
# ~844ms of CPU per tick. Every stat-based identity was shown to collide with a
# real content change:
#
#   (size, mtime)                      a verdict token flipped in place
#                                      ("terminal" -> "sealed  ") is a SAME-SIZE
#                                      rewrite, and cp -p / rsync -a / tar -x
#                                      preserve mtime.
#   + ctime_ns, + inode                narrows the window but does NOT close it.
#                                      Measured on gmk (Linux, tmpfs): a rewrite
#                                      plus os.utime within the same coarse
#                                      timestamp granule (jiffy, ~1-4ms) leaves
#                                      ctime_ns BYTE-IDENTICAL. A bulk `cp -p`
#                                      restore does exactly that.
#
# It passed on macOS/APFS and failed on Linux — the platform that runs it.
#
# The cost being optimised was 844ms per 5-minute tick: a 0.28% duty cycle. The
# cost of being wrong is a silently skipped verdict, which is the incident this
# whole component exists to prevent. So every artifact is read every tick, on
# purpose. Do not re-introduce a stat-keyed skip. If the read cost ever actually
# matters, the only safe key is a hash of the bytes — which still requires the
# read, and therefore saves almost nothing.
# ─────────────────────────────────────────────────────────────────────────────
