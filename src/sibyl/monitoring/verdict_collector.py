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
import json
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

from sibyl.monitoring.verdict_expectations import resolve
from sibyl.monitoring.verdict_ledger import Verdict, extract_verdict, ingest
from sibyl.monitoring.verdict_scan import Fingerprint, ScanCursor, fingerprint_of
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
        self._cursor_path = Path(store_dir) / "scan_cursor.json"
        self._full_scan_marker = Path(store_dir) / ".last_full_scan"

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

    #: Ignore the cursor entirely this often, so any residual stat-collision
    #: self-heals within a day instead of persisting forever. Belt to the
    #: fingerprint's braces — the fingerprint makes an accidental skip
    #: unreachable, this makes even a deliberate one temporary.
    FULL_RESCAN_INTERVAL_S = 6 * 3600.0

    def _load_cursor(self) -> ScanCursor:
        """Read the cursor, or start empty.

        ANY failure yields an EMPTY cursor, which re-reads the whole tree. That
        is the safe direction: extra work, never a skipped artifact. The except
        clause is deliberately broad — an earlier version caught only
        ``(OSError, ValueError, TypeError)``, so structurally-valid-but-wrong
        JSON (``null``, ``[]``, a 1-element entry) raised ``AttributeError`` /
        ``IndexError`` straight out of ``tick``, crash-looping the collector
        every 5 minutes. A diagnostic file must never stop the channel a verdict
        travels on.
        """
        try:
            return ScanCursor.from_dict(json.loads(self._cursor_path.read_text()))
        except FileNotFoundError:
            return ScanCursor()
        except Exception:  # noqa: BLE001 - see docstring: fail open, always
            logger.warning("scan cursor unreadable; re-reading everything", exc_info=True)
            return ScanCursor()

    def _due_for_full_rescan(self, *, now: float) -> bool:
        """True when the cursor should be bypassed for one pass."""
        try:
            return (now - self._full_scan_marker.stat().st_mtime) >= self.FULL_RESCAN_INTERVAL_S
        except OSError:
            return True  # never done one: do it now

    def _save_cursor(self, cursor: ScanCursor) -> None:
        """Persist atomically. A torn cursor would be read as corrupt -> re-read."""
        tmp = self._cursor_path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(cursor.to_dict()))
            os.replace(tmp, self._cursor_path)
        except OSError:
            logger.warning("could not persist scan cursor; next tick re-reads", exc_info=True)

    def scan(self, cursor: ScanCursor | None = None) -> list[tuple[Verdict, str, Fingerprint]]:
        """Extract a verdict from every recognised artifact under the root.

        With a *cursor*, a file whose ``(size, mtime)`` is unchanged since it was
        last INGESTED is skipped without being read. The cursor is coarse on
        purpose: a changed file is re-read and its content hash then decides
        duplicate-vs-conflict in :func:`ingest`, so the cursor can only ever cost
        extra work, never a wrong ingest.

        Returns the stat alongside each verdict so the caller can record the
        cursor entry only AFTER the verdict is durable — recording it here would
        make a failed append permanent.
        """
        base = self.root / RESEARCH_ROOT
        if not base.exists():
            return []
        found: list[tuple[Verdict, str, Fingerprint]] = []
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in _ARTIFACT_SUFFIXES:
                continue
            rel = str(path.relative_to(self.root))
            try:
                before = fingerprint_of(path.stat())
            except OSError:
                continue
            if cursor is not None and cursor.is_unchanged(rel, fingerprint=before):
                continue
            try:
                text = path.read_text(errors="ignore")
                after = fingerprint_of(path.stat())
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
                found.append((v, rel, after))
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
            now = time.time()
            full = self._due_for_full_rescan(now=now)
            cursor = self._load_cursor()
            # A full pass reads everything but still WRITES a fresh cursor, so
            # the next tick is fast again.
            for v, rel, fp in self.scan(None if full else cursor):
                result = ingest(known, v)
                if result.action == "duplicate":
                    # Already recorded: nothing to append, but it HAS been
                    # ingested (durably — append_verdict fsyncs), so the cursor
                    # may skip it next tick.
                    cursor.record(rel, fingerprint=fp)
                    continue
                if result.action == "conflict":
                    logger.warning("verdict conflict: %s", result.message)
                self.store.append_verdict(v)
                # Only now, and never before: recording ahead of the append
                # would make a failed write permanent — the file would read as
                # "seen", never be re-read, and its verdict lost with no trace.
                # DO NOT reorder these two lines.
                cursor.record(rel, fingerprint=fp)
                known = result.rows
            self._save_cursor(cursor)
            if full:
                self._full_scan_marker.touch()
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
