"""B-7: the collector tick.

One pass = scan the research tree, extract verdicts, ingest them, persist, then
deliver whatever is still owed. Designed to be driven by a systemd timer rather
than an event watch, because inotify misses everything that happens while the
collector is down and a verdict missed during a restart is precisely the loss
this component exists to prevent.

**Ordering is the correctness argument**, and everything else follows from it::

    append verdict -> fsync -> send -> on success: append ack -> fsync

The verdict is durable before any send is attempted, so a transport outage costs
a retry rather than a verdict. An ack cannot exist without its verdict, so a
"phantom notification" is unreachable.

The transport is injected. That keeps the tick testable without a network, and
makes a transport outage a first-class tested state instead of an incident.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

from sibyl.monitoring.verdict_expectations import resolve
from sibyl.monitoring.verdict_ledger import Verdict, extract_verdict, ingest
from sibyl.monitoring.verdict_store import VerdictStore

logger = logging.getLogger(__name__)

#: Where verdict artifacts live, relative to the repo root.
RESEARCH_ROOT = "data/research"

#: Suffixes worth reading. Verdicts are JSON; corpora are not.
_ARTIFACT_SUFFIXES = frozenset({".json"})


class CollectorBusy(RuntimeError):
    """Another collector holds the lock; this tick did nothing.

    Raised rather than returning 0, so a caller cannot confuse "locked out" with
    "nothing to deliver". A timer-driven runner catches it and waits for the
    next tick.
    """


class Transport(Protocol):
    """Delivers one verdict. Returns True only on a confirmed send."""

    def send(self, headline: str, body: str) -> bool: ...


def _body(v: Verdict) -> str:
    """The message body — carries the verdict, not just the fact of one.

    A bare "new verdict" ping would recreate the read-latency problem inside the
    new channel: the operator would still have to go and look.
    """
    lines = [
        f"{v.outcome}  ({v.run}/{v.attempt}, {v.kind})",
        v.headline,
        f"source: {v.source}",
    ]
    if v.provenance:
        keep = {
            k: v.provenance[k]
            for k in ("base_seed", "geometry_sha256", "attempt")
            if k in v.provenance
        }
        if keep:
            lines.append(f"provenance: {keep}")
    return "\n".join(lines)


class Collector:
    """Scans for research verdicts and delivers the actionable ones."""

    def __init__(self, *, root: Path, store_dir: Path, transport: Transport) -> None:
        self.root = Path(root)
        self.transport = transport
        self.store = VerdictStore(Path(store_dir) / "verdicts.log", Path(store_dir) / "acks.log")
        self._lock_path = Path(store_dir) / ".collector.lock"
        self._heartbeat_path = Path(store_dir) / ".heartbeat"

    # ---- liveness ------------------------------------------------------

    def heartbeat_age(self) -> float | None:
        """Seconds since the last COMPLETED tick, or ``None`` if never.

        ``None`` is deliberately not "fresh": a collector that has never run is
        the failure mode, not a clean slate. An independent checker treats
        unknown as broken, because with this component down every verdict
        reverts to being silently dropped and "no new rows" is indistinguishable
        from "nothing happened".
        """
        if not self._heartbeat_path.exists():
            return None
        return time.time() - self._heartbeat_path.stat().st_mtime

    def _stamp_heartbeat(self) -> None:
        """Record that a tick finished. Called only after real work.

        PID-alive is insufficient — a collector that runs but has stopped
        scanning looks healthy. Stamping per completed tick measures work.
        A busy-skip deliberately does NOT stamp, or a permanently wedged lock
        would read as healthy forever.
        """
        self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        self._heartbeat_path.write_text(f"{time.time():.0f}\n")

    # ---- single writer -------------------------------------------------

    def try_lock(self) -> bool:
        """Can this process take the collector lock right now?

        The one-writer assumption is load-bearing: two collectors read the same
        pending set and both send before either acks, so the operator is paged
        twice for one verdict — forever, if the overlap is structural (a timer
        interval shorter than a slow tick, or a hand-run collector alongside it).
        Nothing enforced it before.
        """
        with contextlib.suppress(OSError), self.exclusive():
            return True
        return False

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the collector lock, releasing it even if the body raises.

        ``flock`` is released by the kernel when the fd closes, so a crashed
        tick cannot wedge the collector — an advisory lock left behind by a dead
        process is a classic way to silence a channel permanently.
        """
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # ---- one pass -----------------------------------------------------

    def scan(self) -> list[Verdict]:
        """Extract a verdict from EVERY recognised artifact, every tick.

        There is deliberately no stat-based skip. A cursor keyed on
        ``(size, mtime[, ctime, ino])`` was built, measured and removed on
        2026-08-26: on Linux a same-size rewrite plus ``os.utime`` inside one
        coarse-timestamp granule leaves the whole fingerprint byte-identical, so
        a changed verdict would be skipped forever. See the note in
        ``verdict_scan.py``. Re-reading everything costs ~844ms per 5-minute
        tick — a 0.28% duty cycle — and cannot lose a verdict.

        The re-stat after reading is kept: it closes the window where an
        artifact is rewritten WHILE being read, which would otherwise let torn
        bytes be parsed into a verdict that never existed on disk.
        """
        base = self.root / RESEARCH_ROOT
        if not base.exists():
            return []
        found: list[Verdict] = []
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in _ARTIFACT_SUFFIXES:
                continue
            rel = str(path.relative_to(self.root))
            try:
                before = (path.stat().st_size, path.stat().st_mtime_ns)
                text = path.read_text(errors="ignore")
                st = path.stat()
                after = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
            if after != before:
                # Written while we were reading. The bytes we hold may be torn,
                # and recording `before` would freeze a fingerprint that no
                # longer describes the file. Skip WITHOUT recording: the next
                # tick sees a settled file. Costs one interval, never a verdict.
                logger.info("artifact changed mid-read, deferring: %s", rel)
                continue
            try:
                v = extract_verdict(rel, text)
            except Exception:  # noqa: BLE001 - one bad artifact must not kill the pass
                logger.exception("extract_verdict failed, will retry next tick: %s", rel)
                continue
            if v is not None:
                found.append(v)
        return found

    def tick(self) -> int:
        """Run one pass. Returns the number of verdicts delivered.

        Persist first, deliver second. A verdict already in the ledger with the
        same content is a duplicate and is not re-appended; a changed one under
        the same lineage is a ``conflict`` and IS appended, because a revised
        verdict under identical provenance is research-critical.

        Holds the single-writer lock for the whole pass. Two concurrent ticks
        would read the same pending set and both send before either acked,
        paging the operator twice for one verdict.

        :raises CollectorBusy: if another collector holds the lock.
        """
        try:
            ctx = self.exclusive()
            ctx.__enter__()
        except OSError as exc:
            raise CollectorBusy("another collector holds the lock") from exc
        try:
            known = self.store.read_verdicts()
            for v in self.scan():
                result = ingest(known, v)
                if result.action == "duplicate":
                    continue
                if result.action == "conflict":
                    logger.warning("verdict conflict: %s", result.message)
                self.store.append_verdict(v)
                known = result.rows
            self._resolve_absence(known)
            delivered = self._deliver()
            self._stamp_heartbeat()
            return delivered
        finally:
            ctx.__exit__(None, None, None)

    def _resolve_absence(self, verdicts: list[Verdict]) -> None:
        """Turn expired launch registrations into recorded absences (D3).

        A verdict that never arrived is only visible here: the exit status
        is never read, so an unregistered-and-silent run is unrecoverable.
        Only a hard-deadline miss is appended — RUNNING and OVERDUE are states,
        not losses, and paging on them would false-alarm on every slow-but-fine
        run.
        """
        import time as _time

        from sibyl.monitoring.verdict_expectations import NO_ARTIFACT as _MISSING

        now = _time.time()
        expectations = self.store.open_expectations()
        known = {(v.run, v.attempt, v.kind) for v in self.store.read_verdicts()}
        for exp in expectations:
            r = resolve(exp, verdicts=verdicts, expectations=expectations, now=now)
            if r.state != _MISSING:
                continue
            if (exp.run, exp.attempt, "absent") in known:
                continue  # already recorded; do not re-append every tick
            self.store.append_verdict(
                Verdict(
                    source=f"data/research/{exp.run}/{exp.attempt}",
                    run=exp.run,
                    attempt=exp.attempt,
                    kind="absent",
                    outcome=_MISSING,
                    actionable=True,
                    headline=r.headline,
                    content_sha256="",
                    provenance={},
                )
            )

    def _deliver(self) -> int:
        """Send everything still owed. Ack only on a confirmed send."""
        delivered = 0
        # `pending()` is already actionable-only: a routine verdict is recorded
        # and never pending, so it needs no fake ack to stay out of the way.
        for v in self.store.pending():
            try:
                ok = self.transport.send(v.headline, _body(v))
            except Exception:  # noqa: BLE001 - a transport must never kill the tick
                logger.exception("verdict transport raised; will retry next tick")
                continue
            if ok:
                self.store.append_ack(v)
                delivered += 1
            else:
                logger.warning("verdict delivery failed, still pending: %s", v.headline)
        return delivered
