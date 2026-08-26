"""B-7 delivery: the append-only verdict ledger and its ack log.

Two files, both append-only::

    verdicts.log   one JSON record per verdict — appending IS the outbox entry
    acks.log       one JSON record per successful delivery

Un-acked work is a **fold** over the two, never an UPDATE. The ordering that
makes this correct without a transaction::

    append verdict -> fsync -> send -> on 2xx: append ack -> fsync

A crash anywhere leaves either an un-acked verdict (redelivered next tick — a
duplicate send, the safe direction) or an acked one. An ack with no verdict
behind it is unreachable, because the send is driven from a row that is already
durable. This is why the panel's PG case — whose load-bearing argument was a
two-write window producing "a phantom notification with no verdict behind it" —
does not apply.

**Write discipline is load-bearing, not style.** Each record is serialized, then
written with a single ``os.write`` on a descriptor opened ``O_APPEND``, then
``fsync``ed. Handing a large ``json.dumps`` to buffered stdio lets the runtime
split it across several ``write()`` syscalls, which under concurrent writers
interleaves two records into one corrupt line.

**A torn tail line is a retry, not an alarm.** This is deliberately the OPPOSITE
of :mod:`sibyl.monitoring.verdict_ledger`, where a malformed *artifact* becomes
an actionable ``UNPARSEABLE`` row. A half-written line in **our own** ledger is
our own crash; the record it belonged to was never acked, so the next pass
rewrites it. Paging on it would turn every unclean shutdown into a false alarm —
the failure mode this whole component exists to avoid.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from sibyl.monitoring.verdict_expectations import Expectation
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_scan import ack_key, row_to_verdict, unacked, verdict_to_row


def _append_line(path: Path, payload: dict[str, Any]) -> None:
    """Append one record as a single atomic write, then fsync.

    ``O_APPEND`` makes the write's position atomic; doing it in one ``os.write``
    keeps the record from being split. Together that is what lets two writers
    share the file without interleaving a line.

    Records are **self-synchronizing**: each carries a LEADING newline as well as
    a trailing one. Found by crash-torturing this store — a torn write leaves no
    trailing newline, so without the leading one the next append lands on the
    same line, the good record is glued to the torn prefix, the combined line is
    unparseable, and a real verdict is LOST. That would be verdict loss caused by
    the component built to prevent it. The cost is one byte per record and some
    blank lines, which the reader already skips.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    line = ("\n" + json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        # os.write may write FEWER bytes than requested (ENOSPC, quota, EINTR).
        # The first version ignored the return value, so a partial line was
        # fsynced as if complete — defeating the "one write keeps the record
        # whole" invariant and making "an ack cannot exist without its verdict"
        # false. Loop until the record is fully out.
        view = memoryview(line)
        while view:
            written = os.write(fd, view)
            if written <= 0:  # pragma: no cover - defensive
                raise OSError(f"append to {path} made no progress")
            view = view[written:]
        os.fsync(fd)  # a failure here must propagate: the record is NOT durable
    finally:
        os.close(fd)


class LedgerCorruption(RuntimeError):
    """A committed record in the ledger is unreadable.

    Distinct from a torn tail. Raised so that "I cannot read the outbox" can
    never be folded into "nothing is pending" — that translation is exactly the
    original incident, where a verdict sat unread while the health line said OK.
    """


def _read_records(path: Path, *, strict: bool) -> list[dict[str, Any]]:
    """Read the append log.

    Only the LAST non-blank line may be a tear: it is our own interrupted write,
    the record it carried was never acked, and the next pass rewrites it. An
    unparseable line with a complete record AFTER it was already written and
    fsynced — a COMMITTED record that is now gone.

    ``strict=True`` (the verdict log) raises :class:`LedgerCorruption` on that
    case. ``strict=False`` (the ack log) tolerates it, because losing an ack
    costs a duplicate send — the safe direction — while losing a verdict is the
    failure this module exists to prevent.
    """
    if not path.exists():
        return []
    lines = [ln.strip() for ln in path.read_text(errors="ignore").splitlines()]
    lines = [ln for ln in lines if ln]
    out: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        try:
            rec = json.loads(line)
        except ValueError as exc:
            is_tail = idx == len(lines) - 1
            if is_tail:
                continue  # our own in-progress write; retried next pass
            if strict:
                raise LedgerCorruption(
                    f"{path}: line {idx + 1} of {len(lines)} is unreadable but a "
                    f"complete record follows it, so it was committed and is now "
                    f"lost ({exc}). Refusing to report 'nothing pending'."
                ) from exc
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


class VerdictStore:
    """Append-only ledger + ack log for research verdicts."""

    def __init__(self, verdicts_path: Path, acks_path: Path) -> None:
        self.verdicts_path = Path(verdicts_path)
        self.acks_path = Path(acks_path)
        #: Launch registrations (D3). Same directory, same append discipline.
        self.expectations_path = self.verdicts_path.parent / "expected.log"

    # ---- writes -------------------------------------------------------

    def append_verdict(self, v: Verdict, *, at: float | None = None) -> None:
        """Record a verdict. This append IS the outbox entry."""
        row = verdict_to_row(v)
        row["_at"] = time.time() if at is None else at
        _append_line(self.verdicts_path, row)

    def append_ack(self, v: Verdict, *, at: float | None = None) -> None:
        """Record a successful delivery. Only ever called after a transport ack."""
        _append_line(
            self.acks_path,
            {"key": list(ack_key(v)), "_at": time.time() if at is None else at},
        )

    # ---- reads --------------------------------------------------------

    def append_expectation(self, exp: Expectation) -> None:
        """Register a run we expect a verdict from. Written BEFORE the launch."""
        _append_line(self.expectations_path, {"event": "register", **exp.to_row()})

    def cancel_expectation(self, exp: Expectation) -> None:
        """Withdraw a registration whose launch failed.

        Appends a cancellation rather than erasing the row — the register itself
        is history. Without this every failed launch becomes a NO_ARTIFACT page.
        """
        _append_line(self.expectations_path, {"event": "cancel", **exp.to_row()})

    def read_expectations(self) -> list[Expectation]:
        """Every registration ever written, cancellations included."""
        return [
            Expectation.from_row(r)
            for r in _read_records(self.expectations_path, strict=False)
            if r.get("event") == "register"
        ]

    def open_expectations(self) -> list[Expectation]:
        """Registrations that have not been cancelled."""
        cancelled = {
            (str(r["run"]), str(r["attempt"]))
            for r in _read_records(self.expectations_path, strict=False)
            if r.get("event") == "cancel"
        }
        return [e for e in self.read_expectations() if (e.run, e.attempt) not in cancelled]

    def read_verdicts(self) -> list[Verdict]:
        return [row_to_verdict(r) for r in _read_records(self.verdicts_path, strict=True)]

    def read_acks(self) -> set[tuple[str, str, str, str]]:
        keys: set[tuple[str, str, str, str]] = set()
        for rec in _read_records(self.acks_path, strict=False):
            key = rec.get("key")
            if isinstance(key, list) and len(key) == 4:
                keys.add((str(key[0]), str(key[1]), str(key[2]), str(key[3])))
        return keys

    # ---- the fold -----------------------------------------------------

    def pending(self) -> list[Verdict]:
        """Verdicts still owed a delivery — **actionable** and un-acked.

        Routine verdicts are recorded and never pending. Earlier the tick wrote
        an ack for them so they would not inflate :meth:`oldest_pending_age`, but
        an ack means DELIVERED and they were not: the lie was irreversible, and
        if the actionable classification were ever wrong (a new outcome kind
        defaulting to routine) the fake ack would have hidden it permanently.
        """
        acks = self.read_acks()
        return [v for v in unacked(self.read_verdicts(), acks=acks) if v.actionable]

    def oldest_pending_age(self, *, now: float | None = None) -> float | None:
        """Seconds since the oldest undelivered verdict was recorded.

        ``None`` when nothing is pending. This is the health signal the
        independent watchdog alarms on: without it the sweeper retries
        faithfully into a void and a dead notify channel stays silent — which is
        the original incident wearing a different hat.
        """
        acks = self.read_acks()
        stamps = [
            float(rec.get("_at", 0.0))
            for rec in _read_records(self.verdicts_path, strict=True)
            if row_to_verdict(rec).actionable and ack_key(row_to_verdict(rec)) not in acks
        ]
        if not stamps:
            return None
        return (time.time() if now is None else now) - min(stamps)
