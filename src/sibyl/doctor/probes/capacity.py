"""Data files that have outgrown what their consumer was designed for.

THE INCIDENT THIS WOULD HAVE CAUGHT. On 2026-07-31 a daemon sat at 13 GB RSS.
The cause was ``data/validator_decisions.jsonl`` at 2,337,252,888 bytes /
4,710,699 lines, parsed whole into a ``dict[contract_id, list[row]]`` by
:class:`~sibyl.trading.validator_outcome_ledger.ValidatorOutcomeRecorder` on
every settlement. That consumer's own docstring says:

    "For the live volume (a few hundred decisions/day) this is cheap; switch to
    a SQLite index if we ever cross 10^5 decisions."

The number was right there, in the code, for months. Nothing ever compared the
file against it, so nobody learned it was 47x over until a box ran out of RAM.

So this probe is deliberately dumb: a declarative table of "the size this file's
consumer was designed for", and a ``stat()`` per file. The hard part was never
the measurement — it was that no one had written the comparison down anywhere a
machine would read it. Adding a row to :data:`_EXPECTATIONS` is how a
"cheap at current volume" assumption stops being folklore.

READ-ONLY, AND STAT-ONLY. Doctor runs during incidents on boxes that may already
be short on memory, and the files this probe is about are precisely the ones you
must not open. It calls ``stat()`` and never reads a byte — so it stays O(1) on
a 2 GB file, and cannot itself become the second process that materializes one.
That is also why line counts here are ESTIMATED from size and reported as
derived: counting them honestly would mean reading the file.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.doctor.probe import Finding, Severity, SkipProbe

# Repo root resolution mirrors monitoring/scoreboard.py (Path(__file__).parents[N]):
# probes → doctor → sibyl → src → <repo>.
_REPO_ROOT = Path(__file__).resolve().parents[4]

_MIB = 1024 * 1024

# Past the threshold is a WARN; this far past it is a CRITICAL. The consumer is
# not "a bit slow" at 4x — it is usually a different program, because the working
# set has crossed out of cache or out of RAM.
_CRITICAL_RATIO = 4.0


@dataclass(frozen=True)
class FileExpectation:
    """One "this is cheap at current volume" assumption, written down.

    ``max_bytes`` is not a disk-space budget — it is the size the CONSUMER named
    in ``consumer`` was designed to handle. The two diverge exactly when a file
    is small on disk but expensive to consume, which is the case that hurts.

    ``bytes_per_line`` is optional and deliberately so. It is only set where a
    real census produced it; where it was never measured, this probe reports no
    line estimate rather than inventing a divisor. Reporting "N lines" from a
    guessed bytes-per-line is the same class of mistake as the "8.3 index
    generations" that cost the 2026-07-31 investigation an hour — correct
    arithmetic on an ungrounded denominator.
    """

    glob: str
    max_bytes: int
    consumer: str
    note: str
    bytes_per_line: int | None = None


# Seeded from the append-only JSONL files under data/ that have a full-file
# consumer. Every threshold below is traceable to something in the consumer:
# either a row limit its docstring states, or the way it reads the file.
_EXPECTATIONS: tuple[FileExpectation, ...] = (
    FileExpectation(
        glob="validator_decisions.jsonl",
        # The jsonl-rotation policy (monitoring/jsonl_rotation.py POLICIES)
        # keeps a 14-day / 96 MiB live tail here, so the budget is the
        # rotation cap + headroom: past 128 MiB the ROTATION has stopped
        # running, which is exactly what this probe should say. The consumer
        # itself changed after the incident — the recorder now streams a
        # byte-prefiltered scan (and reads the gzip archives when the tail has
        # no hits) instead of building an in-RAM index.
        max_bytes=128 * _MIB,
        consumer=(
            "ValidatorOutcomeRecorder streams a byte-prefiltered scan per settlement; "
            "sibyl-jsonl-rotate.timer keeps a 14d/96MiB tail"
        ),
        note=(
            "the 2026-07-31 13 GB incident file: 2,337,252,888 bytes / 4,710,699 lines "
            "(then 47x its consumer's budget); over-budget now means rotation is dead"
        ),
        # Measured, not assumed: 2,337,252,888 / 4,710,699 = 496.2.
        bytes_per_line=496,
    ),
    FileExpectation(
        glob="validator_outcomes.jsonl",
        # Rotation keeps a 45-day / 160 MiB tail (wider than every recurring
        # reader's <=30d window, with margin); archives carry the rest for the
        # archive-aware load_outcomes(). Budget = rotation cap + headroom:
        # over 192 MiB the rotation has stopped running.
        max_bytes=192 * _MIB,
        consumer=(
            "windowed readers (<=30d tournament/calibration/portal) stream the tail; "
            "sibyl-jsonl-rotate.timer keeps a 45d/160MiB tail"
        ),
        note=(
            "filtered reads (gate folds, OOS windows) stream and stay bounded; the "
            "unfiltered CLI path replays archives + tail deliberately"
        ),
    ),
    FileExpectation(
        # Nested one level under data/: the Phase-C soak ledger.
        glob="research/crypto_rv_soak_events.jsonl",
        # The soak daemon appends ~2k skip-diagnostic rows per ~minute cycle;
        # rotation archives all non-traded rows daily and pins the verdict-
        # bearing traded rows live. Budget = one day of skip rows (~65 MB at
        # the 2026-08 rate) + traded rows + headroom; past 128 MiB rotation
        # has missed at least a day.
        max_bytes=128 * _MIB,
        consumer=(
            "load_soak_events materializes every row for the daily paired-stats scorer; "
            "sibyl-jsonl-rotate.timer archives skip rows daily, traded rows stay live"
        ),
        note=(
            "grew to 1.29 GB unrotated by 2026-08; the STOP/GO verdict reads only "
            "traded rows, so archiving skip diagnostics loses no evidence"
        ),
    ),
    FileExpectation(
        glob="options_trades.jsonl",
        # load_trade_log does path.read_text() then .splitlines() — the whole
        # file as one str plus a list of every line, so peak RAM is a small
        # multiple of file size. Kept low for that reason.
        max_bytes=32 * _MIB,
        consumer="OptionsSleeveLedger replays the whole log via read_text() on every sleeve run",
        note="read_text()+splitlines() peaks at several times file size, unlike a streaming read",
    ),
    FileExpectation(
        glob="settled_crypto_results.jsonl",
        # Streamed line-by-line into a flat contract_id → result dict by both
        # consumers, so it costs far less per byte than the read_text() files.
        max_bytes=128 * _MIB,
        consumer="SettlementReconciler and CryptoSettlementPoller both replay it into a dict",
        note="streamed, not read_text()'d — the cost here is the resident dict, not a file copy",
    ),
    FileExpectation(
        # Nested one level: data/<domain>/rolling_ic.jsonl, one file per domain.
        glob="*/rolling_ic.jsonl",
        # The tightest budget of the five: this one is read inside a web request
        # handler, for every domain, on every hit of the portal widget.
        max_bytes=16 * _MIB,
        consumer="/api/portal/rolling-ic read_text()s each domain sidecar per request",
        note="a request-path full read — growth here shows up as portal latency, not as RSS",
    ),
)


def _severity_for(size_bytes: int, max_bytes: int) -> Severity:
    """Classify one file against its consumer's budget.

    Split out as a pure function so the real incident numbers can be pinned in a
    test without conjuring a 2 GB file to do it.
    """
    if size_bytes <= max_bytes:
        return Severity.OK
    if size_bytes > max_bytes * _CRITICAL_RATIO:
        return Severity.CRITICAL
    return Severity.WARN


class CapacityProbe:
    """Compare append-only data files against what their consumers assume.

    ``data_dir`` defaults to the repo's ``data/`` and is injectable so tests can
    point at a ``tmp_path``; ``expectations`` is injectable for the same reason.
    """

    name = "capacity"
    summary = "Data files that have outgrown what their consumer was designed for"

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        expectations: tuple[FileExpectation, ...] = _EXPECTATIONS,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else _REPO_ROOT / "data"
        self._expectations = expectations

    def run(self) -> list[Finding]:
        if not self._data_dir.is_dir():
            # A checkout without data/ is a fact about where we are running, not
            # a clean bill of health — returning [] here would render as "checked,
            # all clear" for files this host simply does not have.
            raise SkipProbe(f"no data directory at {self._data_dir}")

        findings: list[Finding] = []
        unmatched: list[str] = []
        matched = 0
        vanished = 0

        for expectation in self._expectations:
            paths = sorted(self._data_dir.glob(expectation.glob))
            if not paths:
                unmatched.append(expectation.glob)
                continue
            for path in paths:
                try:
                    stat = path.stat()
                except OSError:
                    # Raced with a rotation between glob and stat. Counted rather
                    # than swallowed: a file that keeps vanishing mid-scan is
                    # itself worth seeing.
                    vanished += 1
                    continue
                matched += 1
                finding = self._assess(path, stat.st_size, stat.st_mtime, expectation)
                if finding is not None:
                    findings.append(finding)

        # Worst first, then biggest first: during an incident the ordering is the triage.
        findings.sort(key=lambda f: (-f.severity, -f.measured["size_bytes"]))
        findings.append(self._summary(matched, unmatched, vanished, len(findings)))
        return findings

    def _assess(
        self,
        path: Path,
        size_bytes: int,
        mtime: float,
        expectation: FileExpectation,
    ) -> Finding | None:
        severity = _severity_for(size_bytes, expectation.max_bytes)
        if severity is Severity.OK:
            return None

        rel = path.relative_to(self._data_dir)
        measured: dict[str, Any] = {
            "path": str(rel),
            "size_bytes": size_bytes,
            "threshold_max_bytes": expectation.max_bytes,
            "mtime_epoch_seconds": mtime,
        }

        # Both operands of the ratio are in `measured` above, so the ratio itself
        # is allowed to be stated — as an inference, under its own label.
        ratio = size_bytes / expectation.max_bytes
        inferred = (
            f"{size_bytes} / {expectation.max_bytes} = {ratio:.1f}x the size its "
            f"consumer was designed for"
        )
        if expectation.bytes_per_line is not None:
            # The divisor is published so nobody has to trust the estimate to
            # check it — but it is named `assumed_`, NOT `measured_`. It is a
            # hardcoded constant from this module, not a number read off the
            # system, and sitting it next to a live `size_bytes` under a
            # "measured_" prefix would make a stale assumption look like a fresh
            # reading. That confusion is the same one that made
            # `market_price_cents` mean something other than a market price.
            measured["assumed_bytes_per_line"] = expectation.bytes_per_line
            est_lines = size_bytes // expectation.bytes_per_line
            inferred += (
                f"; ~{est_lines:,} lines, estimated as {size_bytes} / "
                f"{expectation.bytes_per_line} bytes-per-line — ESTIMATED from size, not counted"
            )

        return Finding(
            probe=self.name,
            severity=severity,
            # Raw numbers only in the headline; the ratio lives in `inferred`.
            headline=(
                f"{rel} is {size_bytes} bytes; its consumer was designed for "
                f"{expectation.max_bytes}"
            ),
            measured=measured,
            inferred=inferred,
            remedy=(
                f"{expectation.consumer}. {expectation.note}. Either bound the read "
                f"(stream/index/window it), rotate the file, or — if the consumer genuinely "
                f"handles this now — raise max_bytes for {expectation.glob!r} in "
                f"sibyl/doctor/probes/capacity.py so the recorded assumption matches reality."
            ),
        )

    def _summary(
        self,
        matched: int,
        unmatched: list[str],
        vanished: int,
        breaches: int,
    ) -> Finding:
        """Always emitted, so the run states what it actually looked at.

        A glob that matches nothing is the way this probe dies quietly: rename a
        file and the check keeps passing forever. That is reported as a NOTE
        rather than left to inference.
        """
        measured: dict[str, Any] = {
            "data_dir": str(self._data_dir),
            "expectations_declared": len(self._expectations),
            "files_matched": matched,
            "globs_without_match": unmatched,
            "files_vanished_during_scan": vanished,
        }
        if unmatched:
            return Finding(
                probe=self.name,
                severity=Severity.NOTE,
                headline=(
                    f"{len(unmatched)} of {len(self._expectations)} declared globs matched "
                    f"no file under {self._data_dir}"
                ),
                measured=measured,
                inferred=(
                    "either this host does not run those producers, or a file was renamed "
                    "and its capacity check has been silently vacuous since"
                ),
                remedy=(
                    "Confirm each unmatched glob against its producer; a stale glob is a "
                    "check that passes because it is asking about nothing."
                ),
            )
        return Finding(
            probe=self.name,
            severity=Severity.OK,
            headline=f"{matched} data file(s) checked against their consumers' budgets",
            measured=measured,
            inferred=f"{breaches} over budget",
        )


__all__ = ["CapacityProbe", "FileExpectation"]
