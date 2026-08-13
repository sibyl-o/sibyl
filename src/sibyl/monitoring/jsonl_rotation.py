"""Size/age rotation for the append-only JSONL ledgers under ``data/``.

WHY THIS EXISTS. Three append-only JSONL files grew past every bound their
consumers were designed for (``sibyl doctor``'s capacity probe flags the first
two CRITICAL): ``data/validator_decisions.jsonl`` (2.34 GB / ~4.7M lines — the
2026-07-31 13 GB RSS incident file), ``data/validator_outcomes.jsonl``
(288 MB), and ``data/research/crypto_rv_soak_events.jsonl`` (1.29 GB — the
soak daemon appends ~2k skip-diagnostic rows per ~minute cycle). Nothing ever
rotated them, so every full-file consumer paid for the entire history on every
read and /home filled up.

DESIGN. Every writer of these files is OPEN-PER-APPEND (``path.open("a")`` per
row — ``record_decision``, ``ValidatorOutcomeRecorder.on_settlement``,
``CryptoSettlementPoller``, ``settlement_outcome_projector``,
``append_soak_event``); no daemon holds a persistent handle. That makes
copy-then-``os.replace`` rotation safe: a writer that appends after the
rotation's final read simply lands in the freshly replaced file on its next
``open("a")``. The rotation:

1. recovers any interrupted previous rotation (see CRASH SAFETY);
2. streams the live file once, partitioning each line into KEEP (inside the
   retention window, or protected by the policy's predicate) or ARCHIVE, and
   streams the ARCHIVE lines into a gzip temp under
   ``<live_dir>/archive/<stem>/``;
3. fsyncs the temp, RE-READS it, and verifies its line count equals the
   archived count — any mismatch aborts with the raw file untouched
   (fail-closed: nothing is removed from the live file until a verified
   compressed copy is durable);
4. renames the verified temp to ``<segment>.pending`` — from here on a
   ``.pending`` file is BY CONSTRUCTION complete and verified;
5. writes the KEEP lines to a temp file, drains concurrently appended lines
   into it, and ``os.replace``s it over the live file (original mtime is
   restored — mtime means "last append", and incident_digest's taker-liveness
   clock reads it);
6. renames ``.pending`` to the final ``<stem>.<UTC-ts>.jsonl.gz``, which is
   the only name readers ever see.

CRASH SAFETY (the no-loss AND no-duplicate argument, per crash window):

* crash before step 4 — only a ``*.tmp`` exists; live untouched. Recovery
  deletes stray tmps (unverifiable) and the rerun redoes everything.
  No loss, no duplicate.
* crash between steps 4 and 5 — ``.pending`` holds a verified copy of rows
  that ALSO still sit in live. Readers see each row once (``.pending`` is
  invisible to them). Recovery subtracts the pending segment's lines from
  live (multiset, sha1-of-line counts), replaces live, then finalizes the
  pending. No loss, no duplicate. (The old ordering — publish the segment
  BEFORE replacing live — turned this window into permanent duplicate
  history: the rerun re-archived the same rows into a second segment.)
* crash between steps 5 and 6 — live is already the tail; the archived rows
  exist only in ``.pending``, which is verified and durable. They are
  invisible to readers until recovery finalizes the pending at the next run
  (at most one timer period). Recovery's subtraction removes ~nothing and
  finalizes. No loss, no duplicate.
* byte-identical rows are the one caveat of the subtraction: recovery keeps
  the multiset union correct but cannot tell two byte-equal copies apart, so
  a crash can collapse duplicate copies that straddle the boundary. Decision
  and outcome rows carry microsecond timestamps (byte-equal rows do not occur
  in practice); soak skip rows can byte-collide but are diagnostics no
  verdict reads.

CONCURRENCY, HONESTLY. The drain loop re-reads the live file until its size is
stable, so lines appended during the rotation survive. The residual race is
the window between the drain loop's final read and ``os.replace``: a writer
that appends exactly there wrote to the old inode, which the replace unlinks.
The loss is AT MOST the rows appended in that sub-millisecond window, and only
whole rows (writers append one complete line per ``open("a")``). This is the
same trade ``logrotate copytruncate`` makes, documented instead of implied.
Rotation runs from a daily quiet-hours timer (``sibyl-jsonl-rotate.timer``) to
keep even that window mostly idle.

TIMESTAMP INVARIANT (what makes archive segments skippable). Every row's
timestamp field is stamped at or before the moment it is appended (decision
``timestamp`` = append time; outcome ``settled_at`` is always in the past when
the settle path appends the row). A segment named with rotation instant ``T``
(truncated to whole seconds) therefore holds only rows timestamped strictly
before ``T + 1s``, so a windowed reader may skip it iff ``T + 1s <= since`` —
rows timestamped exactly at ``since`` stay visible, and second-truncation can
never hide a sub-second row. :func:`archive_segments` implements exactly this.

CONSUMER ROUTES (the per-reader audit — every known reader and how it copes):

==========================================================  ==================
Reader (window)                                             Route
==========================================================  ==================
``load_outcomes`` (ledger's canonical reader) and through   archive-aware
it: ``binary_gate`` fold windows; ``scoreboard_pairs.       loader
paired_comparison`` crypto (``settled_since`` = the
trial's FROZEN ``registered_at`` — a pre-registered OOS
window that must never degrade to the live tail, and does
not: segments older than ``since`` are provably skippable,
newer ones are read); portal ``validator_progress`` (30d);
CLI summary (full history)
``tournament.score_round_for_binary_challenger`` (30d)      archive-aware (via
                                                            ``load_outcomes``)
``tournament.cohort_prediction_correlation`` — the          archive-aware (via
ADR-005 §5 diversity gate reads FULL history                ``load_outcomes``)
``alpha_decay_watcher`` (30d recent + 60d baseline = 90d,   archive-aware (via
wider than the 45d tail)                                    ``load_outcomes``)
``ValidatorOutcomeRecorder._decisions_for`` (join; long-    archive-aware
dated contracts, e.g. KXNFLMVP, decide months before        (live ∪ archives,
settlement)                                                 line-deduped)
``CryptoSettlementPoller._latest_decisions`` +              live-tail-only BY
``settle_crypto_cohort_outcomes`` — candidates bounded to   DESIGN (5d << 14d
5d settle age (Kalshi's ~2-3d result window + margin)       tail)
``CryptoSettlementPoller._settled_pairs`` outcome dedup —   live-tail-only BY
only guards the 5d-bounded candidates above                 DESIGN
``rolling_calibration.build_rolling_calibrator`` (30d from  live-tail-only BY
latest row) + ``refit_rolling_calibrators`` — 30d < 45d     DESIGN: a model
tail; cap-binding is loudly flagged (``cap_evicted``)       idle >45d SHOULD
                                                            refit to None,
                                                            not to stale rows
``flywheel_status`` funnel counts + 30d IC                  live-tail-only BY
                                                            DESIGN (its
                                                            docstring says so)
portal last-1000-lines expert panel (newest rows only)      live-tail-only BY
                                                            DESIGN
``compute_paired_comparison`` (soak STOP/GO verdict)        live-only: traded
                                                            rows are PINNED
                                                            live by ``protect``
``incident_digest`` taker-liveness clock                    mtime only
                                                            (preserved across
                                                            rotation)
research scripts (diagnose/recalibrate/retrain/v17-watch)   live tail by
— operator-run, not on any gate                             default; full
                                                            history via
                                                            ``zcat`` of
                                                            archives
==========================================================  ==================

EXCLUDED FILES (not rotated here, on purpose):
``data/settled_crypto_results.jsonl`` (M5 reconciler's authoritative replay
cache), ``logs/trading/settlements.jsonl`` (already rotated nightly; the
projector reads rotated siblings), ``data/options_trades.jsonl`` (sleeves
replay the whole log; within its 32 MiB budget).
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024

# Below this live-file size rotation is a no-op: the file is harmless at this
# size, and skipping keeps the daily timer idempotent and cheap (a re-run right
# after a rotation archives nothing and rewrites nothing).
DEFAULT_TRIGGER_BYTES = 8 * _MIB

# Segment names sort lexically == chronologically, and the embedded timestamp
# is the rotation instant every row in the segment provably precedes.
_SEGMENT_TS_FORMAT = "%Y%m%dT%H%M%SZ"

# The drain loop re-reads until the live file stops growing between passes.
# Bounded so a pathologically hot writer cannot pin the rotation forever; the
# residual race window is documented in the module docstring.
_DRAIN_MAX_PASSES = 5
_DRAIN_SETTLE_SECONDS = 0.05


@dataclass(frozen=True)
class RotationPolicy:
    """Retention contract for one append-only JSONL file, declared in code.

    ``keep_days`` — rows whose timestamp is within this window of ``now`` stay
    in the live file. ``0.0`` means "no age-based tail": every unprotected row
    is archived at each rotation (the soak-skip-diagnostics case).

    ``max_live_bytes`` — hard cap on the kept tail. When the age window holds
    more bytes than this, the OLDEST unprotected kept lines are archived until
    the tail fits, and the result flags ``cap_evicted`` so the conflict between
    the two knobs is visible rather than silent.

    ``timestamp_keys`` — row fields tried in order for the retention
    timestamp. A row with no parsable timestamp cannot prove it is inside the
    window, so it is ARCHIVED (preserved in the segment, never deleted) —
    fail-closed toward the bounded live file, fail-safe toward preservation.

    ``protect`` — rows this predicate accepts NEVER leave the live file
    (e.g. soak ``traded`` rows: the STOP/GO paired stats need every one of
    them, and there are only ever a few thousand). Malformed lines cannot
    prove protection and are archived. A predicate that RAISES fails the whole
    rotation (raw file untouched) — silently pinning or archiving rows whose
    protection status is unknown would corrupt the policy either way, and a
    broken predicate is a bug that must surface, not a condition to paper over.
    """

    name: str
    relpath: str
    keep_days: float
    max_live_bytes: int
    timestamp_keys: tuple[str, ...] = ()
    protect: Callable[[dict[str, Any]], bool] | None = None
    trigger_bytes: int = DEFAULT_TRIGGER_BYTES


def _soak_protect(row: dict[str, Any]) -> bool:
    """Soak rows that carry (or will carry) P&L evidence stay live forever.

    ``compute_paired_comparison`` derives the Phase-C STOP/GO verdict from
    traded rows only — open rows (settled later by a separate appended row)
    and settled rows alike — deduped on ``(event_ticker, density_variant,
    opened_at)``. Skip rows (``traded=False``, ~2k per poll cycle) contribute
    nothing to the verdict and are pure diagnostics, so only they age out.
    """
    return row.get("traded") is True


# The declared file list. Retention rationale, per file:
#
# validator_decisions.jsonl — CryptoSettlementPoller and
#   settle_crypto_cohort_outcomes bound their candidate set to contracts
#   settled within 5 days (Kalshi's ~2-3d result window + margin), so 14 days
#   of live tail covers every path that can still act on a decision row. The
#   one consumer that genuinely needs older rows — the
#   ValidatorOutcomeRecorder join for long-dated contracts (e.g. KXNFLMVP,
#   decided months before settlement) — reads the archive segments through
#   iter_archive_lines. 96 MiB cap ≈ 200k rows at the measured 496 B/row.
#   CAP-BINDS REALITY: 14d is the design intent, but at the incident-era write
#   rate (~4.7M rows over ~3 months ≈ 50k rows/day ≈ 25 MB/day) the 96 MiB cap
#   binds at ~4 days — deliberately so. The cap is the doctor-clearing
#   guarantee; every consumer that could need more than the cap-bound tail is
#   archive-aware (the join) or 5d-bounded (the pollers), and cap_evicted
#   warns loudly whenever the cap, not the window, decided the tail.
#
# validator_outcomes.jsonl — the widest RECURRING reader is
#   alpha_decay_watcher's 30d-recent vs 60d-baseline split (archive-aware
#   after this change); every other recurring reader (tournament
#   score_round_for_binary_challenger, rolling_calibration, flywheel_status
#   score window, refit_rolling_calibrators, portal 7d/30d Brier) uses a
#   <=30-day window, so a 45-day tail keeps them whole with 50% margin. The
#   pre-registered paired-comparison reads (settled_since = a trial's frozen
#   registered_at) go through the archive-aware load_outcomes and never
#   shrink. 160 MiB cap sits above 45d at the observed ~3 MB/day rate, so it
#   only binds if the write rate explodes — and says so when it does.
#
# crypto_rv_soak_events.jsonl — verdict-bearing (traded) rows are protected
#   live forever; skip diagnostics are archived on every rotation
#   (keep_days=0; skip rows carry no timestamp field at all, so an age window
#   could not apply anyway), so the byte cap only ever engages against the
#   protected traded rows — a few thousand rows by design, never near 96 MiB.
#   The cap sits BELOW the doctor budget (128 MiB in probes/capacity.py) so a
#   healthy rotated file can never draw a capacity finding. incident_digest
#   reads only the file's mtime (taker liveness); rotation preserves it.
POLICIES: tuple[RotationPolicy, ...] = (
    RotationPolicy(
        name="validator_decisions",
        relpath="data/validator_decisions.jsonl",
        keep_days=14.0,
        max_live_bytes=96 * _MIB,
        timestamp_keys=("timestamp",),
    ),
    RotationPolicy(
        name="validator_outcomes",
        relpath="data/validator_outcomes.jsonl",
        keep_days=45.0,
        max_live_bytes=160 * _MIB,
        timestamp_keys=("settled_at",),
    ),
    RotationPolicy(
        name="crypto_rv_soak_events",
        relpath="data/research/crypto_rv_soak_events.jsonl",
        keep_days=0.0,
        max_live_bytes=96 * _MIB,
        timestamp_keys=(),
        protect=_soak_protect,
    ),
)


@dataclass
class RotationResult:
    """What one rotation pass did — every count a test can pin."""

    name: str
    path: str
    rotated: bool
    reason: str
    lines_seen: int = 0
    lines_kept: int = 0
    lines_archived: int = 0
    lines_drained: int = 0  # appended concurrently, preserved into the new live
    cap_evicted: int = 0  # kept-by-age lines archived because max_live_bytes bound
    segment_path: str | None = None
    segment_bytes: int | None = None
    recovered_pending: int = 0  # interrupted-rotation segments finalized at start
    recovered_rows_deduped: int = 0  # live rows removed because a pending held them

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "rotated": self.rotated,
            "reason": self.reason,
            "lines_seen": self.lines_seen,
            "lines_kept": self.lines_kept,
            "lines_archived": self.lines_archived,
            "lines_drained": self.lines_drained,
            "cap_evicted": self.cap_evicted,
            "segment_path": self.segment_path,
            "segment_bytes": self.segment_bytes,
            "recovered_pending": self.recovered_pending,
            "recovered_rows_deduped": self.recovered_rows_deduped,
        }


class RotationError(RuntimeError):
    """A rotation aborted fail-closed; the live file is untouched."""


def default_archive_dir(live_path: Path) -> Path:
    """``<live_dir>/archive/<stem>/`` — the one derivation every consumer shares."""
    stem = live_path.name
    if stem.endswith(".jsonl"):
        stem = stem[: -len(".jsonl")]
    return live_path.parent / "archive" / stem


def segment_timestamp(segment: Path) -> datetime | None:
    """Parse the rotation instant out of ``<stem>.<ts>.jsonl.gz``; None if alien."""
    parts = segment.name.split(".")
    # <stem>.<ts>.jsonl.gz — the timestamp is the token before "jsonl".
    for token in parts:
        if len(token) == len("YYYYmmddTHHMMSSZ") and token.endswith("Z"):
            try:
                return datetime.strptime(token, _SEGMENT_TS_FORMAT).replace(tzinfo=UTC)
            except ValueError:
                continue
    return None


def archive_segments(live_path: Path, *, since: datetime | None = None) -> list[Path]:
    """The file's archive segments, oldest first (``.pending``/``.tmp`` excluded).

    ``since`` skips a segment iff ``segment_ts + 1s <= since``. Two boundary
    cases make the ``+ 1s`` load-bearing (both were off-by-one bugs before):

    * exact equality — a row timestamped exactly ``since`` may sit in a
      segment NAMED ``since`` (rows precede their rotation instant, and the
      row filter downstream keeps ``ts == since``), so that segment must be
      scanned, not skipped;
    * second truncation — segment names truncate the rotation instant to
      whole seconds, so a segment named ``T`` can hold rows appended up to
      ``T + 0.999…s``; only ``T + 1s <= since`` proves every row predates
      ``since``.

    Segments whose name carries no parsable timestamp are always included:
    they cannot prove they are skippable.
    """
    adir = default_archive_dir(live_path)
    if not adir.is_dir():
        return []
    out: list[Path] = []
    for seg in sorted(adir.glob(f"{adir.name}.*.jsonl.gz")):
        if since is not None:
            ts = segment_timestamp(seg)
            if ts is not None and ts + timedelta(seconds=1) <= since:
                continue
        out.append(seg)
    return out


def iter_archive_lines(
    live_path: Path,
    *,
    since: datetime | None = None,
    strict: bool = False,
) -> Iterator[bytes]:
    """Raw lines from the archive segments (oldest first), then nothing else.

    An unreadable segment means the caller is seeing PARTIAL HISTORY. Default
    behavior is log-at-ERROR and continue — these iterators run on settle
    paths and inside gates where raising would trade a measurement gap for an
    outage — but the log is loud and names the blind spot. ``strict=True``
    raises :class:`RotationError` instead, for callers that must not compute
    on a silently truncated history.
    """
    for seg in archive_segments(live_path, since=since):
        try:
            with gzip.open(seg, "rb") as fh:
                yield from fh
        except OSError as exc:
            if strict:
                raise RotationError(f"unreadable archive segment {seg}: {exc}") from exc
            logger.error(
                "jsonl_rotation: PARTIAL HISTORY — archive segment %s is unreadable "
                "(%s); every row in it is invisible to this read",
                seg,
                exc,
            )


def iter_history_lines(
    live_path: Path,
    *,
    since: datetime | None = None,
    strict: bool = False,
) -> Iterator[bytes]:
    """Raw lines across archives (oldest first) then the live file.

    The full-history view a formerly full-file consumer reads to keep its
    window intact after rotation. Missing live file yields archives only;
    missing both yields nothing. ``strict`` is forwarded to
    :func:`iter_archive_lines` (raise on unreadable segments instead of the
    default loud-log-and-continue).
    """
    yield from iter_archive_lines(live_path, since=since, strict=strict)
    if live_path.is_file():
        with live_path.open("rb") as fh:
            yield from fh


def _parse_row_ts(row: dict[str, Any], keys: tuple[str, ...]) -> datetime | None:
    for key in keys:
        raw = row.get(key)
        if not raw:
            continue
        try:
            ts = datetime.fromisoformat(str(raw))
        except ValueError:
            continue
        return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts
    return None


def _read_complete_lines(fh: Any, start: int) -> tuple[list[bytes], int, bytes]:
    """Complete (newline-terminated) lines from ``start`` to EOF.

    Returns ``(lines, offset_after_last_complete_line, partial_tail)``. The
    partial tail is a line still being appended (no trailing newline yet) — it
    is never partitioned or archived; the drain loop re-reads it once complete.
    """
    fh.seek(start)
    lines: list[bytes] = []
    offset = start
    for raw in fh:
        if not raw.endswith(b"\n"):
            return lines, offset, raw
        lines.append(raw)
        offset += len(raw)
    return lines, offset, b""


def _next_segment_path(archive_dir: Path, stem: str, now: datetime) -> Path:
    base = f"{stem}.{now.strftime(_SEGMENT_TS_FORMAT)}"
    candidate = archive_dir / f"{base}.jsonl.gz"
    suffix = 1
    while candidate.exists():
        candidate = archive_dir / f"{base}-{suffix}.jsonl.gz"
        suffix += 1
    return candidate


def _fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:  # pragma: no cover - platform-dependent (e.g. no dir fds)
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover
        pass
    finally:
        os.close(fd)


def _count_gzip_lines(path: Path) -> int:
    n = 0
    with gzip.open(path, "rb") as fh:
        for _ in fh:
            n += 1
    return n


def _line_digest(raw: bytes) -> bytes:
    """Identity of one raw line for the recovery multiset (sha1 of the bytes)."""
    import hashlib

    return hashlib.sha1(raw).digest()


def _restore_mtime(path: Path, stat: os.stat_result) -> None:
    """Best-effort: put the pre-replace (atime, mtime) back on the new inode.

    mtime on these files means "time of last append" — incident_digest's
    taker-liveness clock reads it — and a rotation is not an append, so the
    replace must not refresh it.
    """
    try:
        os.utime(path, (stat.st_atime, stat.st_mtime))
    except OSError:  # pragma: no cover - a failed utime must not fail a rotation
        logger.warning("jsonl_rotation: could not restore mtime on %s", path)


def _recover_interrupted(live: Path, archive_dir: Path, result: RotationResult) -> None:
    """Converge any interrupted previous rotation (module docstring, CRASH SAFETY).

    ``*.jsonl.gz.tmp`` files are unverifiable partial writes — deleted (their
    rows are still in the live file). A ``*.jsonl.gz.pending`` file is BY
    CONSTRUCTION a verified, fsynced segment whose live-replace and/or
    finalize never happened: subtract its lines from live (multiset — a crash
    BEFORE the live-replace leaves them duplicated there; a crash AFTER
    removes nothing), then finalize it under the name readers see. Either
    crash window converges to exactly-once history.
    """
    if not archive_dir.is_dir():
        return
    stem = archive_dir.name
    for stray in sorted(archive_dir.glob(f"{stem}.*.jsonl.gz.tmp")):
        logger.warning("jsonl_rotation: deleting unverified temp %s", stray)
        stray.unlink(missing_ok=True)

    for pending in sorted(archive_dir.glob(f"{stem}.*.jsonl.gz.pending")):
        counts: dict[bytes, int] = {}
        pending_lines = 0
        with gzip.open(pending, "rb") as fh:
            for raw in fh:
                digest = _line_digest(raw)
                counts[digest] = counts.get(digest, 0) + 1
                pending_lines += 1

        removed = 0
        if live.is_file() and pending_lines:
            live_stat = live.stat()
            tmp = live.with_name(live.name + ".recover-tmp")
            try:
                with tmp.open("wb") as out, live.open("rb") as fh:
                    for raw in fh:
                        if raw.endswith(b"\n"):
                            digest = _line_digest(raw)
                            if counts.get(digest, 0) > 0:
                                counts[digest] -= 1
                                removed += 1
                                continue
                        out.write(raw)  # torn tail passes through verbatim
                    out.flush()
                    os.fsync(out.fileno())
                if removed:
                    os.replace(tmp, live)
                    _fsync_dir(live.parent)
                    _restore_mtime(live, live_stat)
            finally:
                tmp.unlink(missing_ok=True)

        final = pending.with_name(pending.name[: -len(".pending")])
        if final.exists():  # a completed twin from a re-run collision
            final = _next_segment_path(
                archive_dir, stem, datetime.now(UTC)
            )  # pragma: no cover - requires a same-name crash+rerun collision
        os.replace(pending, final)
        _fsync_dir(archive_dir)
        result.recovered_pending += 1
        result.recovered_rows_deduped += removed
        logger.warning(
            "jsonl_rotation: recovered interrupted rotation — finalized %s "
            "(%d rows, %d duplicate rows removed from live)",
            final,
            pending_lines,
            removed,
        )


def rotate_file(
    policy: RotationPolicy,
    *,
    root: Path,
    now: datetime | None = None,
    dry_run: bool = False,
    _pre_replace_hook: Callable[[], None] | None = None,
    _pre_finalize_hook: Callable[[], None] | None = None,
) -> RotationResult:
    """Rotate one file per its policy. Fail-closed: any error before the live
    ``os.replace`` leaves the live file byte-identical, and any crash AFTER it
    is converged by :func:`_recover_interrupted` on the next run (the pending
    segment is already verified and durable by then). See CRASH SAFETY in the
    module docstring for the window-by-window argument.

    ``_pre_replace_hook`` runs after the drain loop's final read and before
    the live ``os.replace`` (the documented at-most-lose-N race window);
    ``_pre_finalize_hook`` runs after the live replace and before the pending
    segment is finalized (the crash window recovery must converge). Both are
    test seams.
    """
    now = now or datetime.now(UTC)
    live = root / policy.relpath
    result = RotationResult(name=policy.name, path=str(live), rotated=False, reason="")

    if not dry_run:
        _recover_interrupted(live, default_archive_dir(live), result)

    if not live.is_file():
        result.reason = "missing"
        return result
    size0 = live.stat().st_size
    if size0 <= policy.trigger_bytes:
        result.reason = f"under trigger ({size0} <= {policy.trigger_bytes} bytes)"
        return result

    cutoff = now - timedelta(days=policy.keep_days)
    kept: list[bytes] = []
    kept_protected: list[bool] = []
    kept_bytes = 0
    archived = 0

    archive_dir = default_archive_dir(live)
    stem = archive_dir.name

    if dry_run:
        # Streamed: never holds the file in memory (the whole point on a
        # multi-GB first run).
        with live.open("rb") as fh:
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break  # torn tail — not classified either way
                result.lines_seen += 1
                keep, _prot = _classify(raw, policy, cutoff)
                if keep:
                    kept_bytes += len(raw)
                    result.lines_kept += 1
                else:
                    archived += 1
        result.lines_archived = archived
        if kept_bytes > policy.max_live_bytes:
            result.reason = "dry-run (cap would evict further lines)"
        else:
            result.reason = "dry-run"
        return result

    archive_dir.mkdir(parents=True, exist_ok=True)
    segment = _next_segment_path(archive_dir, stem, now)
    tmp_segment = segment.with_name(segment.name + ".tmp")
    tmp_live = live.with_name(live.name + ".rotate-tmp")

    try:
        with live.open("rb") as fh, gzip.open(tmp_segment, "wb") as gz:
            # Streamed partition: ARCHIVE lines go straight to the gzip and
            # are never held; only the bounded KEEP tail stays in memory. A
            # torn final line (no newline yet) is left unconsumed for the
            # drain loop.
            consumed = 0
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break
                consumed += len(raw)
                result.lines_seen += 1
                keep, protected = _classify(raw, policy, cutoff)
                if keep:
                    kept.append(raw)
                    kept_protected.append(protected)
                    kept_bytes += len(raw)
                else:
                    gz.write(raw)
                    archived += 1

            # Enforce the byte cap on the kept tail: oldest unprotected lines
            # spill to the SAME segment. (They land after younger archive
            # lines inside the segment — order within a segment is not a
            # contract; consumers key on row timestamps.)
            if kept_bytes > policy.max_live_bytes:
                spill: list[int] = []
                for i, raw in enumerate(kept):
                    if kept_bytes <= policy.max_live_bytes:
                        break
                    if kept_protected[i]:
                        continue
                    spill.append(i)
                    kept_bytes -= len(raw)
                for i in spill:
                    gz.write(kept[i])
                if spill:
                    logger.warning(
                        "jsonl_rotation[%s]: max_live_bytes=%d bound before keep_days=%.1f "
                        "did — archived %d in-window lines (write rate outgrew the policy)",
                        policy.name,
                        policy.max_live_bytes,
                        policy.keep_days,
                        len(spill),
                    )
                spill_set = set(spill)
                kept = [raw for i, raw in enumerate(kept) if i not in spill_set]
                archived += len(spill)
                result.cap_evicted = len(spill)

        result.lines_archived = archived
        result.lines_kept = len(kept)

        if archived == 0:
            # Nothing ages out — the tail already IS the file. No segment, no
            # rewrite: this is what makes an immediate re-run a no-op.
            tmp_segment.unlink(missing_ok=True)
            result.reason = "nothing to archive"
            return result

        # Fail-closed ordering: the segment must be durable AND verified
        # before a single byte leaves the live file.
        _fsync_path(tmp_segment)
        recount = _count_gzip_lines(tmp_segment)
        if recount != archived:
            raise RotationError(
                f"{policy.name}: segment verification failed "
                f"({recount} lines re-read != {archived} written)"
            )
        # Verified temp → .pending (atomic, same dir). From here the archived
        # rows are durable under a name recovery treats as authoritative — and
        # that readers cannot see yet. Publishing happens ONLY after the live
        # replace: publishing first turned a crash between the two steps into
        # permanent duplicate history (the rerun re-archived the same rows
        # into a second segment). See CRASH SAFETY in the module docstring.
        pending = segment.with_name(segment.name + ".pending")
        os.replace(tmp_segment, pending)
        _fsync_dir(archive_dir)

        # Build the new live file: kept tail + everything appended since the
        # partition read, drained until the file stops growing.
        with tmp_live.open("wb") as out:
            for raw in kept:
                out.write(raw)
            with live.open("rb") as fh:
                partial = b""
                for _pass in range(_DRAIN_MAX_PASSES):
                    new_lines, consumed, partial = _read_complete_lines(fh, consumed)
                    for raw in new_lines:
                        out.write(raw)
                        result.lines_drained += 1
                    # Converged: this pass found nothing new and the file has
                    # not grown past what we have consumed.
                    if not new_lines and live.stat().st_size <= consumed + len(partial):
                        break
                    time.sleep(_DRAIN_SETTLE_SECONDS)
                if partial:
                    # A torn tail (writer mid-append at our final read). The
                    # completing bytes may land in the OLD inode, so carrying
                    # the fragment bare would splice it onto the next row ever
                    # appended to the NEW file, corrupting that row too. A
                    # newline quarantines the damage to this one fragment —
                    # every reader already skips malformed lines.
                    out.write(partial + b"\n")
            out.flush()
            os.fsync(out.fileno())

        # Captured BEFORE the replace: mtime means "last append", and the
        # incident digest's taker-liveness clock reads it off this file.
        live_stat = live.stat()
        if _pre_replace_hook is not None:
            _pre_replace_hook()
        os.replace(tmp_live, live)
        _fsync_dir(live.parent)
        _restore_mtime(live, live_stat)

        # Publish: only now does the segment become visible to readers.
        if _pre_finalize_hook is not None:
            _pre_finalize_hook()
        os.replace(pending, segment)
        _fsync_dir(archive_dir)
        result.segment_path = str(segment)
        result.segment_bytes = segment.stat().st_size
        result.rotated = True
        result.reason = "rotated"
        return result
    finally:
        # A .pending file is authoritative once created (verified + fsynced)
        # and MUST survive a crash for recovery to converge — only the
        # unverified temps are cleaned up here.
        tmp_segment.unlink(missing_ok=True)
        tmp_live.unlink(missing_ok=True)


def _classify(raw: bytes, policy: RotationPolicy, cutoff: datetime) -> tuple[bool, bool]:
    """(keep, protected) for one raw line.

    Malformed JSON and rows without a parsable timestamp go to the ARCHIVE:
    they cannot prove membership in the live window (or protection), and the
    archive preserves them losslessly for forensics.
    """
    stripped = raw.strip()
    if not stripped:
        return (False, False)
    try:
        row = json.loads(stripped)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return (False, False)
    if not isinstance(row, dict):
        return (False, False)
    if policy.protect is not None:
        # A raising predicate PROPAGATES and fails the rotation (raw file
        # untouched, rotate_all reports FAILED). Silently pinning the row
        # would grow the live file without bound behind a broken predicate;
        # silently archiving it could strip protection from verdict evidence.
        # Either silent choice corrupts the policy — a bug must surface.
        if policy.protect(row):
            return (True, True)
    ts = _parse_row_ts(row, policy.timestamp_keys)
    if ts is None:
        return (False, False)
    return (ts >= cutoff, False)


def rotate_all(
    *,
    root: Path,
    policies: tuple[RotationPolicy, ...] = POLICIES,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[RotationResult]:
    """Rotate every declared file; one file's failure never blocks the rest."""
    results: list[RotationResult] = []
    for policy in policies:
        try:
            results.append(rotate_file(policy, root=root, now=now, dry_run=dry_run))
        except Exception as exc:  # noqa: BLE001 - reported per file, raw untouched
            logger.exception("jsonl_rotation: %s failed", policy.name)
            results.append(
                RotationResult(
                    name=policy.name,
                    path=str(root / policy.relpath),
                    rotated=False,
                    reason=f"FAILED: {type(exc).__name__}: {exc}",
                )
            )
    return results


__all__ = [
    "POLICIES",
    "RotationError",
    "RotationPolicy",
    "RotationResult",
    "archive_segments",
    "default_archive_dir",
    "iter_archive_lines",
    "iter_history_lines",
    "rotate_all",
    "rotate_file",
    "segment_timestamp",
]
