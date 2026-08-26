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

import os
from dataclasses import asdict, dataclass, field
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


#: How the file is fingerprinted: ``(size, mtime_ns, ctime_ns, inode)``.
#: All four are INTEGERS so a JSON round-trip is exact — ``st_mtime`` is a float
#: whose spacing near the current epoch is ~238ns, which silently widens the
#: collision window the fingerprint exists to close.
Fingerprint = tuple[int, int, int, int]


@dataclass
class ScanCursor:
    """Durable record of what has already been ingested.

    Keyed on a stat fingerprint rather than a content hash so the common case —
    a rescan over unchanged files — costs a ``stat`` rather than a read.

    **Why ctime and inode are in the key, not just (size, mtime).** A panel
    review (2026-08-26, 7/7 legs) found that ``(size, mtime)`` is not a content
    identity, and that the collision is reachable in exactly this workload: a
    verdict token flipped in place (``HALT`` -> ``STOP``, ``PASS`` -> ``FAIL``)
    is a SAME-SIZE rewrite, and ``cp -p`` / ``rsync -a`` / ``tar -x`` all
    preserve mtime. That combination would make the changed verdict skip
    forever — the precise incident this collector exists to prevent.

    ``st_ctime_ns`` closes it: the kernel stamps it on any data or metadata
    write and userspace cannot set it via ``utimensat``, which is why git's stat
    cache includes it. ``st_ino`` closes replace-by-rename and path reuse.

    The cost is spurious re-reads on ``chmod``/``chown`` (which bump ctime).
    That is the correct direction: a false POSITIVE costs one read, a false
    NEGATIVE costs a verdict.
    """

    seen: dict[str, Fingerprint] = field(default_factory=dict)

    def record(self, path: str, *, fingerprint: Fingerprint) -> None:
        self.seen[path] = fingerprint

    def is_unchanged(self, path: str, *, fingerprint: Fingerprint) -> bool:
        return self.seen.get(path) == fingerprint

    def to_dict(self) -> dict[str, Any]:
        return {"seen": {p: list(v) for p, v in self.seen.items()}}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScanCursor:
        """Parse, or raise — callers treat ANY failure as "start empty".

        Deliberately strict: a fingerprint that is not exactly four integers is
        corrupt, and a corrupt cursor must re-read the tree rather than be
        partially trusted.
        """
        if not isinstance(data, dict):
            raise ValueError("cursor is not an object")
        raw = data.get("seen") or {}
        if not isinstance(raw, dict):
            raise ValueError("cursor 'seen' is not an object")
        seen: dict[str, Fingerprint] = {}
        for path, v in raw.items():
            if not isinstance(v, (list, tuple)) or len(v) != 4:
                raise ValueError(f"cursor entry for {path!r} is not a 4-tuple")
            seen[str(path)] = (int(v[0]), int(v[1]), int(v[2]), int(v[3]))
        return cls(seen=seen)


def fingerprint_of(st: os.stat_result) -> Fingerprint:
    """Build the fingerprint from a stat result. One place, so it cannot drift."""
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
