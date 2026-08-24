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


@dataclass
class ScanCursor:
    """Durable record of what has already been ingested.

    Keyed on ``(size, mtime)`` rather than a content hash so the common case —
    a rescan over unchanged files — costs a ``stat`` rather than a read. A
    changed file is re-read and its content hash then decides duplicate-vs-
    conflict in :func:`sibyl.monitoring.verdict_ledger.ingest`, so a coarse
    cursor cannot cause a wrong ingest, only extra work.
    """

    seen: dict[str, tuple[int, float]] = field(default_factory=dict)

    def record(self, path: str, *, size: int, mtime: float) -> None:
        self.seen[path] = (size, mtime)

    def is_unchanged(self, path: str, *, size: int, mtime: float) -> bool:
        return self.seen.get(path) == (size, mtime)

    def to_dict(self) -> dict[str, Any]:
        return {"seen": {p: list(v) for p, v in self.seen.items()}}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScanCursor:
        raw = data.get("seen", {}) or {}
        return cls(seen={p: (int(v[0]), float(v[1])) for p, v in raw.items()})
