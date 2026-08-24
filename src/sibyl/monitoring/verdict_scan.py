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
    """Serialize a verdict for the ledger.

    ``notified_at`` is born ``None``: **the ledger is the outbox**. A row that
    exists but has not been delivered is the state the retry sweeper looks for,
    so delivery cannot be lost by a crash between the append and the send.
    """
    row = asdict(v)
    row["notified_at"] = None
    return row


def row_to_verdict(row: dict[str, Any]) -> Verdict:
    """Inverse of :func:`verdict_to_row`, ignoring delivery bookkeeping."""
    fields = {k: val for k, val in row.items() if k != "notified_at"}
    return Verdict(**fields)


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
