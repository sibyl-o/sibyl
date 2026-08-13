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

1. streams the live file once, partitioning each line into KEEP (inside the
   retention window, or protected by the policy's predicate) or ARCHIVE;
2. streams the ARCHIVE lines into a gzip segment under
   ``<live_dir>/archive/<stem>/<stem>.<UTC-ts>.jsonl.gz``;
3. fsyncs the segment, RE-READS it, and verifies its line count equals the
   archived count — any mismatch aborts with the raw file untouched
   (fail-closed: nothing is removed from the live file until a verified
   compressed copy is durable);
4. writes the KEEP lines to a temp file, drains any lines concurrently
   appended during steps 1-3 into it, and ``os.replace``s it over the live
   file.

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
the settle path appends the row). Therefore a segment rotated at time ``T``
contains only rows whose timestamps are ``<= T``, and a windowed reader with
``since >= T`` may skip that segment entirely — :func:`iter_history_lines`
relies on this.

CONSUMERS. Archive-aware readers (``load_outcomes``,
``ValidatorOutcomeRecorder._decisions_for``) see the full history through
:func:`iter_history_lines` / :func:`iter_archive_lines`; bounded-window
readers (30d tournament/calibration windows, the 5d-bounded settlement
pollers) read the live tail, which the per-file retention below keeps wider
than every recurring window. Research scripts that want everything can
``zcat data/archive/<stem>/*.gz | cat - <live>``.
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
    prove protection and are archived.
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
#   could not apply anyway). incident_digest reads only the file's mtime
#   (taker liveness), which appends keep fresh regardless of rotation.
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
        max_live_bytes=192 * _MIB,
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
    """The file's archive segments, oldest first.

    ``since`` skips segments rotated at or before it — sound because every row
    in a segment was appended (and therefore timestamped) no later than the
    segment's rotation instant (module docstring, "TIMESTAMP INVARIANT").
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
            if ts is not None and ts <= since:
                continue
        out.append(seg)
    return out


def iter_archive_lines(live_path: Path, *, since: datetime | None = None) -> Iterator[bytes]:
    """Raw lines from the archive segments (oldest first), then nothing else.

    Fail-soft per segment: a corrupt/unreadable segment is logged and skipped
    rather than killing the caller (these run on settle paths and gates).
    """
    for seg in archive_segments(live_path, since=since):
        try:
            with gzip.open(seg, "rb") as fh:
                yield from fh
        except OSError:
            logger.warning("jsonl_rotation: unreadable archive segment %s (skipped)", seg)


def iter_history_lines(live_path: Path, *, since: datetime | None = None) -> Iterator[bytes]:
    """Raw lines across archives (oldest first) then the live file.

    The full-history view a formerly full-file consumer reads to keep its
    window intact after rotation. Missing live file yields archives only;
    missing both yields nothing.
    """
    yield from iter_archive_lines(live_path, since=since)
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


def rotate_file(
    policy: RotationPolicy,
    *,
    root: Path,
    now: datetime | None = None,
    dry_run: bool = False,
    _pre_replace_hook: Callable[[], None] | None = None,
) -> RotationResult:
    """Rotate one file per its policy. Fail-closed: any error before the final
    ``os.replace`` leaves the live file byte-identical to what a crash would.

    ``_pre_replace_hook`` is a test seam: it runs after the drain loop's final
    read and before ``os.replace``, i.e. inside the documented at-most-lose-N
    race window, so the race can be exercised deterministically.
    """
    now = now or datetime.now(UTC)
    live = root / policy.relpath
    result = RotationResult(name=policy.name, path=str(live), rotated=False, reason="")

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
        os.replace(tmp_segment, segment)
        _fsync_dir(archive_dir)
        result.segment_path = str(segment)
        result.segment_bytes = segment.stat().st_size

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

        if _pre_replace_hook is not None:
            _pre_replace_hook()
        os.replace(tmp_live, live)
        _fsync_dir(live.parent)
        result.rotated = True
        result.reason = "rotated"
        return result
    finally:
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
        try:
            if policy.protect(row):
                return (True, True)
        except Exception:  # noqa: BLE001 - a broken predicate must not lose data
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
