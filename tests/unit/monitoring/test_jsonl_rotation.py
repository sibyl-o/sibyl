"""Unit tests for the JSONL ledger rotation (monitoring/jsonl_rotation.py).

The invariants under test are the module's contract:

* conservation — every pre-rotation line ends up in exactly one of {live tail,
  archive segment}, and concurrent appends are drained into the tail;
* fail-closed — a compression/verification failure leaves the raw file
  byte-identical and writes no segment;
* the documented race — a write landing between the drain loop's final read
  and ``os.replace`` loses AT MOST those lines, nothing else;
* idempotence — an immediate re-run archives nothing and rewrites nothing;
* archive-aware readers — ``iter_history_lines`` / ``load_outcomes`` /
  ``ValidatorOutcomeRecorder._decisions_for`` span segments + tail.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.monitoring import jsonl_rotation as jr
from sibyl.monitoring.jsonl_rotation import (
    RotationPolicy,
    archive_segments,
    default_archive_dir,
    iter_history_lines,
    rotate_file,
    segment_timestamp,
)

NOW = datetime(2026, 8, 13, 4, 20, 0, tzinfo=UTC)


def _row(ts: datetime | None, **extra) -> str:
    row: dict = dict(extra)
    if ts is not None:
        row["timestamp"] = ts.isoformat()
    return json.dumps(row)


def _write_lines(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines))


def _policy(tmp_path, **kw) -> RotationPolicy:
    return RotationPolicy(
        name=kw.pop("name", "test"),
        relpath=kw.pop("relpath", "data/test.jsonl"),
        keep_days=kw.pop("keep_days", 7.0),
        max_live_bytes=kw.pop("max_live_bytes", 10 * 1024 * 1024),
        timestamp_keys=kw.pop("timestamp_keys", ("timestamp",)),
        trigger_bytes=kw.pop("trigger_bytes", 0),
        **kw,
    )


def _read_lines(path) -> list[str]:
    lines: list[str] = path.read_text().splitlines()
    return lines


def _read_segment(seg) -> list[str]:
    with gzip.open(seg, "rt") as fh:
        return [line.rstrip("\n") for line in fh]


# ── conservation ─────────────────────────────────────────────────────────────


def test_rotation_preserves_every_line(tmp_path):
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(50)]
    new = [_row(NOW - timedelta(days=1), i=100 + i) for i in range(20)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + new)

    policy = _policy(tmp_path)
    result = rotate_file(policy, root=tmp_path, now=NOW)

    assert result.rotated
    assert result.lines_seen == 70
    assert result.lines_kept == 20
    assert result.lines_archived == 50
    assert _read_lines(live) == new

    (seg,) = archive_segments(live)
    assert _read_segment(seg) == old
    # Conservation: live tail + archive == exactly the original lines.
    assert sorted(_read_lines(live) + _read_segment(seg)) == sorted(old + new)


def test_malformed_and_untimestamped_lines_are_archived_not_lost(tmp_path):
    keep = _row(NOW - timedelta(hours=1), i=1)
    junk = "{not json"
    no_ts = json.dumps({"i": 2})
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, [junk, no_ts, keep])

    result = rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)

    assert result.lines_kept == 1
    assert result.lines_archived == 2
    assert _read_lines(live) == [keep]
    (seg,) = archive_segments(live)
    assert _read_segment(seg) == [junk, no_ts]


def test_protected_rows_never_leave_the_live_file(tmp_path):
    """The soak policy shape: traded rows pinned live, skip rows archived."""
    traded = json.dumps({"traded": True, "event_ticker": "KXBTCD-X"})
    skips = [json.dumps({"traded": False, "skip_reason": "no_edge", "i": i}) for i in range(10)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, [skips[0], traded, *skips[1:]])

    policy = _policy(
        tmp_path,
        keep_days=0.0,
        timestamp_keys=(),
        protect=lambda row: row.get("traded") is True,
    )
    result = rotate_file(policy, root=tmp_path, now=NOW)

    assert result.lines_kept == 1
    assert result.lines_archived == 10
    assert _read_lines(live) == [traded]
    (seg,) = archive_segments(live)
    assert sorted(_read_segment(seg)) == sorted(skips)


def test_byte_cap_evicts_oldest_unprotected_first_and_flags_it(tmp_path):
    # All rows inside the age window; cap forces the oldest out.
    rows = [_row(NOW - timedelta(hours=48 - i), i=i) for i in range(10)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, rows)
    line_bytes = len(rows[0]) + 1

    policy = _policy(tmp_path, keep_days=7.0, max_live_bytes=5 * line_bytes)
    result = rotate_file(policy, root=tmp_path, now=NOW)

    assert result.cap_evicted == 5
    assert result.lines_archived == 5
    assert _read_lines(live) == rows[5:]
    (seg,) = archive_segments(live)
    assert sorted(_read_segment(seg)) == sorted(rows[:5])


# ── fail-closed ──────────────────────────────────────────────────────────────


def test_compression_failure_leaves_raw_untouched(tmp_path, monkeypatch):
    rows = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, rows)
    before = live.read_bytes()

    real_open = gzip.open

    def broken_open(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(jr.gzip, "open", broken_open)
    with pytest.raises(OSError):
        rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)
    monkeypatch.setattr(jr.gzip, "open", real_open)

    assert live.read_bytes() == before
    assert archive_segments(live) == []  # no tmp/partial segment left behind


def test_verification_mismatch_aborts_without_touching_raw(tmp_path, monkeypatch):
    rows = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, rows)
    before = live.read_bytes()

    monkeypatch.setattr(jr, "_count_gzip_lines", lambda path: 999)
    with pytest.raises(jr.RotationError):
        rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)

    assert live.read_bytes() == before
    assert archive_segments(live) == []


def test_rotate_all_isolates_one_files_failure(tmp_path, monkeypatch):
    ok_rows = [_row(NOW - timedelta(days=30), i=i) for i in range(3)]
    a = tmp_path / "data/a.jsonl"
    b = tmp_path / "data/b.jsonl"
    _write_lines(a, ok_rows)
    _write_lines(b, ok_rows)

    policies = (
        _policy(tmp_path, name="a", relpath="data/a.jsonl"),
        _policy(tmp_path, name="b", relpath="data/b.jsonl"),
    )
    monkeypatch.setattr(
        jr,
        "_count_gzip_lines",
        lambda path: 999 if "a." in path.name else 3,
    )
    results = jr.rotate_all(root=tmp_path, policies=policies, now=NOW)

    assert results[0].reason.startswith("FAILED")
    assert results[1].rotated
    assert _read_lines(a) == ok_rows  # failed file untouched


# ── concurrency ──────────────────────────────────────────────────────────────


def test_lines_appended_during_rotation_are_drained(tmp_path):
    rows = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, rows)
    concurrent = _row(NOW, i="concurrent")

    # Append after the partition read but before the replace — the drain loop
    # must carry it into the new live file.
    def appender():
        with live.open("a") as fh:
            fh.write(concurrent + "\n")

    # The hook runs before os.replace; the drain pass has already run, so this
    # exercises the drain loop only if we append during partition instead.
    # Simplest deterministic injection: append right now (pre-rotation the
    # file has 5 lines; the appended line postdates the partition offset).
    result = None

    orig_read = jr._read_complete_lines
    calls = {"n": 0}

    def read_with_midway_append(fh, start):
        calls["n"] += 1
        if calls["n"] == 1:
            out = orig_read(fh, start)
            appender()  # lands after the partition read's EOF
            return out
        return orig_read(fh, start)

    try:
        jr._read_complete_lines = read_with_midway_append
        result = rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)
    finally:
        jr._read_complete_lines = orig_read

    assert result.rotated
    assert result.lines_drained == 1
    assert _read_lines(live) == [concurrent]


def test_race_window_loses_at_most_the_final_append(tmp_path):
    """The documented copytruncate-style race, pinned: a row appended between
    the drain loop's final read and os.replace is lost from the live file —
    and NOTHING else is."""
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    fresh = [_row(NOW - timedelta(hours=1), i=i) for i in range(3)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + fresh)
    racer = _row(NOW, i="racer")

    def append_in_the_window():
        with live.open("a") as fh:
            fh.write(racer + "\n")

    result = rotate_file(
        _policy(tmp_path),
        root=tmp_path,
        now=NOW,
        _pre_replace_hook=append_in_the_window,
    )

    assert result.rotated
    # The racer is gone — that is the documented at-most-N loss…
    assert _read_lines(live) == fresh
    # …and the loss is bounded: every pre-race line survives exactly once.
    (seg,) = archive_segments(live)
    assert sorted(_read_lines(live) + _read_segment(seg)) == sorted(old + fresh)


class SimulatedCrash(RuntimeError):
    pass


def _history(live) -> list[str]:
    return [line.decode().rstrip("\n") for line in iter_history_lines(live)]


def test_crash_between_pending_and_live_replace_converges(tmp_path):
    """CRASH SAFETY window 2: segment verified (.pending), live NOT yet
    replaced. Readers see each row once; the re-run must converge to
    exactly-once with NO duplicate second segment (the old ordering's bug)."""
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    fresh = [_row(NOW - timedelta(hours=1), i=10 + i) for i in range(3)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + fresh)
    policy = _policy(tmp_path)

    def crash():
        raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        rotate_file(policy, root=tmp_path, now=NOW, _pre_replace_hook=crash)

    # Crashed state: live untouched, pending invisible to readers → no dup, no loss.
    assert _read_lines(live) == old + fresh
    assert archive_segments(live) == []
    assert _history(live) == old + fresh

    # Re-run converges: recovery subtracts + finalizes; ONE segment, exact
    # conservation, no duplicates.
    result = rotate_file(policy, root=tmp_path, now=NOW)
    assert result.recovered_pending == 1
    assert result.recovered_rows_deduped == 5
    (seg,) = archive_segments(live)
    assert _read_lines(live) == fresh
    assert sorted(_read_lines(live) + _read_segment(seg)) == sorted(old + fresh)
    # And the re-run found nothing further to archive (idempotent).
    assert result.reason == "nothing to archive"


def test_crash_between_live_replace_and_finalize_converges(tmp_path):
    """CRASH SAFETY window 3: live already the tail, segment still .pending.
    The archived rows are temporarily invisible; the re-run must finalize the
    pending without loss or duplication."""
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    fresh = [_row(NOW - timedelta(hours=1), i=10 + i) for i in range(3)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + fresh)
    policy = _policy(tmp_path)

    def crash():
        raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        rotate_file(policy, root=tmp_path, now=NOW, _pre_finalize_hook=crash)

    # Crashed state: live is the tail; archived rows only in .pending
    # (invisible until recovery — the documented at-most-one-timer-period gap).
    assert _read_lines(live) == fresh
    assert archive_segments(live) == []

    result = rotate_file(policy, root=tmp_path, now=NOW)
    assert result.recovered_pending == 1
    assert result.recovered_rows_deduped == 0  # live had no copies to remove
    (seg,) = archive_segments(live)
    assert _read_lines(live) == fresh
    assert _read_segment(seg) == old
    assert sorted(_read_lines(live) + _read_segment(seg)) == sorted(old + fresh)


def test_repeated_crash_and_rerun_never_duplicates(tmp_path):
    """The consensus blocker, end to end: crash in window 2, then crash in
    window 3 on the recovery-bearing rerun, then a clean run — history must
    still be exactly-once."""
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(4)]
    fresh = [_row(NOW - timedelta(hours=1), i=10 + i) for i in range(2)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + fresh)
    policy = _policy(tmp_path)

    def crash():
        raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        rotate_file(policy, root=tmp_path, now=NOW, _pre_replace_hook=crash)
    # A late append lands while the first rotation sits crashed, so the rerun
    # has NEW rows to archive and genuinely reaches window 3.
    late_old = _row(NOW - timedelta(days=20), i=99)
    with live.open("a") as fh:
        fh.write(late_old + "\n")
    # Recovery completes at the start of the next call (it runs first and is
    # idempotent), then that call's own rotation crashes in window 3.
    with pytest.raises(SimulatedCrash):
        rotate_file(policy, root=tmp_path, now=NOW, _pre_finalize_hook=crash)
    result = rotate_file(policy, root=tmp_path, now=NOW)
    assert result.recovered_pending == 1  # the window-3 pending, finalized now

    segments = archive_segments(live)
    assert len(segments) == 2
    all_lines = _read_lines(live) + [line for s in segments for line in _read_segment(s)]
    assert sorted(all_lines) == sorted(old + fresh + [late_old])
    assert _read_lines(live) == fresh


def test_throwing_protect_predicate_fails_the_rotation(tmp_path):
    """A broken protect predicate must fail closed (raw untouched), never
    silently pin or archive rows whose protection status is unknown."""
    rows = [json.dumps({"traded": True, "i": i}) for i in range(3)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, rows)
    before = live.read_bytes()

    def broken(row):
        raise ValueError("boom")

    policy = _policy(tmp_path, keep_days=0.0, timestamp_keys=(), protect=broken)
    with pytest.raises(ValueError):
        rotate_file(policy, root=tmp_path, now=NOW)
    assert live.read_bytes() == before
    assert archive_segments(live) == []

    results = jr.rotate_all(root=tmp_path, policies=(policy,), now=NOW)
    assert results[0].reason.startswith("FAILED")
    assert live.read_bytes() == before


def test_rotation_preserves_live_mtime(tmp_path):
    """mtime means "last append" (incident_digest's taker-liveness clock reads
    it); a rotation is not an append and must not refresh it."""
    import os as _os

    old = [_row(NOW - timedelta(days=30), i=i) for i in range(3)]
    fresh = [_row(NOW - timedelta(hours=1), i=10 + i) for i in range(2)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + fresh)
    stamp = (NOW - timedelta(hours=6)).timestamp()
    _os.utime(live, (stamp, stamp))

    result = rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)

    assert result.rotated
    assert live.stat().st_mtime == pytest.approx(stamp, abs=1e-3)


def test_iter_archive_lines_strict_raises_on_corrupt_segment(tmp_path):
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, [_row(NOW - timedelta(days=30), i=1)])
    rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)
    (seg,) = archive_segments(live)
    seg.write_bytes(b"this is not gzip")

    # Default: loud log, degraded-but-alive read (the settle path must not die).
    assert list(jr.iter_archive_lines(live)) == []
    # Strict: a caller that must not compute on partial history gets a raise.
    with pytest.raises(jr.RotationError):
        list(jr.iter_archive_lines(live, strict=True))


def test_torn_final_line_is_quarantined_with_newline(tmp_path):
    keep = _row(NOW - timedelta(hours=1), i=1)
    live = tmp_path / "data/test.jsonl"
    old = _row(NOW - timedelta(days=30), i=0)
    live.parent.mkdir(parents=True)
    live.write_text(old + "\n" + keep + "\n" + '{"torn": tru')  # no newline

    result = rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)

    assert result.rotated
    lines = _read_lines(live)
    # The fragment is carried, newline-terminated, so the NEXT append cannot
    # be spliced onto it; every reader skips it as malformed JSON.
    assert lines == [keep, '{"torn": tru']


# ── idempotence ──────────────────────────────────────────────────────────────


def test_rerun_is_a_noop(tmp_path):
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    fresh = [_row(NOW - timedelta(hours=1), i=i) for i in range(5)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old + fresh)
    policy = _policy(tmp_path)

    first = rotate_file(policy, root=tmp_path, now=NOW)
    assert first.rotated
    second = rotate_file(policy, root=tmp_path, now=NOW)

    assert not second.rotated
    assert second.reason == "nothing to archive"
    assert _read_lines(live) == fresh
    assert len(archive_segments(live)) == 1  # no empty second segment


def test_under_trigger_is_skipped_without_reading(tmp_path):
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, [_row(NOW - timedelta(days=30), i=1)])
    policy = _policy(tmp_path, trigger_bytes=10 * 1024 * 1024)

    result = rotate_file(policy, root=tmp_path, now=NOW)

    assert not result.rotated
    assert "under trigger" in result.reason


def test_dry_run_writes_nothing(tmp_path):
    old = [_row(NOW - timedelta(days=30), i=i) for i in range(5)]
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, old)
    before = live.read_bytes()

    result = rotate_file(_policy(tmp_path), root=tmp_path, now=NOW, dry_run=True)

    assert not result.rotated
    assert result.lines_archived == 5
    assert live.read_bytes() == before
    assert archive_segments(live) == []


# ── segments & archive-aware iteration ───────────────────────────────────────


def test_segment_timestamp_roundtrip(tmp_path):
    live = tmp_path / "data/test.jsonl"
    _write_lines(live, [_row(NOW - timedelta(days=30), i=1)])
    result = rotate_file(_policy(tmp_path), root=tmp_path, now=NOW)
    seg = archive_segments(live)[0]
    assert str(seg) == result.segment_path
    assert segment_timestamp(seg) == NOW.replace(microsecond=0)
    assert default_archive_dir(live) == tmp_path / "data/archive/test"


def test_same_second_rotations_get_distinct_segments(tmp_path):
    live = tmp_path / "data/test.jsonl"
    policy = _policy(tmp_path)
    _write_lines(live, [_row(NOW - timedelta(days=30), i=1)])
    rotate_file(policy, root=tmp_path, now=NOW)
    _write_lines(live, [_row(NOW - timedelta(days=30), i=2)])
    rotate_file(policy, root=tmp_path, now=NOW)
    assert len(archive_segments(live)) == 2


def test_iter_history_spans_archives_then_live_in_order(tmp_path):
    live = tmp_path / "data/test.jsonl"
    policy = _policy(tmp_path)
    day = timedelta(days=1)

    batch1 = [_row(NOW - 40 * day, i=i) for i in range(3)]
    _write_lines(live, batch1)
    rotate_file(policy, root=tmp_path, now=NOW - 30 * day)

    batch2 = [_row(NOW - 20 * day, i=10 + i) for i in range(3)]
    _write_lines(live, batch2)
    rotate_file(policy, root=tmp_path, now=NOW - 10 * day)

    batch3 = [_row(NOW - day, i=20 + i) for i in range(3)]
    _write_lines(live, batch3)

    got = [line.decode().rstrip("\n") for line in iter_history_lines(live)]
    assert got == batch1 + batch2 + batch3


def test_iter_history_since_skips_provably_old_segments(tmp_path):
    live = tmp_path / "data/test.jsonl"
    policy = _policy(tmp_path)
    day = timedelta(days=1)

    batch1 = [_row(NOW - 40 * day, i=i) for i in range(3)]
    _write_lines(live, batch1)
    rotate_file(policy, root=tmp_path, now=NOW - 30 * day)
    batch2 = [_row(NOW - 20 * day, i=10 + i) for i in range(3)]
    _write_lines(live, batch2)
    rotate_file(policy, root=tmp_path, now=NOW - 10 * day)
    live.write_text("")

    # A segment named T is skippable only once T + 1s <= since: segment names
    # truncate to whole seconds, so rows can carry timestamps up to T+0.999s.
    got = [
        line.decode().rstrip("\n")
        for line in iter_history_lines(live, since=NOW - 30 * day + timedelta(seconds=1))
    ]
    assert got == batch2

    # since == the segment's own rotation instant must SCAN it — a row
    # timestamped exactly `since` may sit inside (exact-equality visibility).
    got = [line.decode().rstrip("\n") for line in iter_history_lines(live, since=NOW - 30 * day)]
    assert got == batch1 + batch2

    # A since BEFORE the first rotation instant keeps both.
    got = [line.decode().rstrip("\n") for line in iter_history_lines(live, since=NOW - 31 * day)]
    assert got == batch1 + batch2


def test_boundary_row_at_exact_since_stays_visible(tmp_path):
    """End-to-end pin of the off-by-one: a row settled exactly at `since`,
    archived into a segment named that same second, must be returned by a
    load_outcomes(settled_since=since) read."""
    from sibyl.trading.validator_outcome_ledger import load_outcomes

    live = tmp_path / "data/validator_outcomes.jsonl"
    boundary = NOW - timedelta(days=30)
    # Sub-second: appended 0.4s after the named second — truncation must not hide it.
    subsecond = boundary + timedelta(microseconds=400_000)
    _write_lines(
        live,
        [
            json.dumps({"settled_at": boundary.isoformat(), "domain": "crypto", "i": 0}),
            json.dumps({"settled_at": subsecond.isoformat(), "domain": "crypto", "i": 1}),
        ],
    )
    # keep_days=0 forces both rows into the archive segment, which is named
    # with the rotation instant truncated to the SAME second the rows carry.
    policy = _policy(
        tmp_path,
        relpath="data/validator_outcomes.jsonl",
        keep_days=0.0,
        timestamp_keys=("settled_at",),
    )
    result = rotate_file(policy, root=tmp_path, now=boundary + timedelta(microseconds=500_000))
    assert result.lines_archived == 2

    rows = load_outcomes(live, settled_since=boundary)
    assert [r["i"] for r in rows] == [0, 1]
    rows = load_outcomes(live, settled_since=subsecond)
    assert [r["i"] for r in rows] == [1]


def test_iter_history_survives_missing_live_file(tmp_path):
    live = tmp_path / "data/test.jsonl"
    policy = _policy(tmp_path)
    batch = [_row(NOW - timedelta(days=30), i=i) for i in range(3)]
    _write_lines(live, batch)
    rotate_file(policy, root=tmp_path, now=NOW)
    live.unlink()
    got = [line.decode().rstrip("\n") for line in iter_history_lines(live)]
    assert got == batch


# ── archive-aware consumers ──────────────────────────────────────────────────


def _outcome_row(settled: datetime, **extra) -> str:
    row = {"settled_at": settled.isoformat(), "domain": "crypto", **extra}
    return json.dumps(row)


def test_load_outcomes_spans_rotation(tmp_path):
    from sibyl.trading.validator_outcome_ledger import load_outcomes

    live = tmp_path / "data/validator_outcomes.jsonl"
    policy = _policy(
        tmp_path,
        relpath="data/validator_outcomes.jsonl",
        keep_days=45.0,
        timestamp_keys=("settled_at",),
    )
    day = timedelta(days=1)
    old = [_outcome_row(NOW - 60 * day, i=i) for i in range(4)]
    _write_lines(live, old)
    rotate_file(policy, root=tmp_path, now=NOW)
    fresh = [_outcome_row(NOW - day, i=10 + i) for i in range(2)]
    with live.open("a") as fh:
        fh.write("".join(line + "\n" for line in fresh))

    # Unfiltered read = full history (archives + tail).
    assert len(load_outcomes(live)) == 6
    # Windowed read inside the tail still bounded and correct.
    rows = load_outcomes(live, settled_since=NOW - 10 * day)
    assert [r["i"] for r in rows] == [10, 11]
    # Windowed read WIDER than the tail reaches into the archives.
    rows = load_outcomes(live, settled_since=NOW - 90 * day)
    assert len(rows) == 6


def _decision_line(ts: datetime, contract_id: str, decision: str = "approve") -> str:
    return json.dumps(
        {
            "timestamp": ts.isoformat(),
            "contract_id": contract_id,
            "decision": decision,
            "signal": {"side": "yes"},
        }
    )


def test_decisions_join_spans_archives_and_live(tmp_path):
    from sibyl.trading.validator_outcome_ledger import ValidatorOutcomeRecorder

    live = tmp_path / "data/validator_decisions.jsonl"
    policy = _policy(
        tmp_path,
        relpath="data/validator_decisions.jsonl",
        keep_days=14.0,
        timestamp_keys=("timestamp",),
    )
    day = timedelta(days=1)
    long_dated = _decision_line(NOW - 90 * day, "KXNFLMVP-26-JALLEN")
    straddle_old = _decision_line(NOW - 60 * day, "KXNFLGAME-STRADDLE", decision="reduce")
    _write_lines(live, [long_dated, straddle_old])
    rotate_file(policy, root=tmp_path, now=NOW)
    fresh = _decision_line(NOW, "KXBTCD-FRESH")
    straddle_new = _decision_line(NOW - 1 * day, "KXNFLGAME-STRADDLE", decision="approve")
    with live.open("a") as fh:
        fh.write(fresh + "\n" + straddle_new + "\n")

    recorder = ValidatorOutcomeRecorder(
        decisions_path=live,
        outcomes_path=tmp_path / "data/validator_outcomes.jsonl",
    )
    # Fresh contract: found in the live tail.
    assert [r["contract_id"] for r in recorder._decisions_for("KXBTCD-FRESH")] == ["KXBTCD-FRESH"]
    # Rotated-out long-dated contract: found in the archives.
    hits = recorder._decisions_for("KXNFLMVP-26-JALLEN")
    assert [r["contract_id"] for r in hits] == ["KXNFLMVP-26-JALLEN"]
    # STRADDLE: two DISTINCT decisions on opposite sides of the rotation
    # cutoff — BOTH visible, archive row first (chronological file order).
    hits = recorder._decisions_for("KXNFLGAME-STRADDLE")
    assert [r["decision"] for r in hits] == ["reduce", "approve"]
    # Absent everywhere: still empty.
    assert recorder._decisions_for("KXNOPE-NOTHING") == []


def test_decisions_join_preserves_within_file_duplicates(tmp_path):
    """Pre-existing contract, preserved across the archive boundary: duplicate
    identical rows WITHIN a file each join (each produces its own outcome row
    — see test_validator_outcome_scan.py, which pins the same for the live
    file). Exactly-once ACROSS the boundary is the rotation's conservation
    invariant, pinned by the crash tests above — so the union needs no dedupe."""
    from sibyl.trading.validator_outcome_ledger import ValidatorOutcomeRecorder

    live = tmp_path / "data/validator_decisions.jsonl"
    line = _decision_line(NOW - 60 * timedelta(days=1), "KXNFLMVP-26-DUP")
    _write_lines(live, [line, line])  # two identical rows, both archived
    rotate_file(
        _policy(
            tmp_path,
            relpath="data/validator_decisions.jsonl",
            keep_days=14.0,
            timestamp_keys=("timestamp",),
        ),
        root=tmp_path,
        now=NOW,
    )

    recorder = ValidatorOutcomeRecorder(
        decisions_path=live,
        outcomes_path=tmp_path / "data/validator_outcomes.jsonl",
    )
    assert len(recorder._decisions_for("KXNFLMVP-26-DUP")) == 2
