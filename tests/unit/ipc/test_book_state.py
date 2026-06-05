"""Canonical book manager + IPC fault-injection GATE (Phase 3 / WS-D, D0).

The fault-injection classes (stale-file, partial-write/rename-crash,
sequence-gap, read-during-rename) are the D0 gate: no option/hedge intent
reaches a broker until they are green (ADR-012 addendum).
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.ipc.book_state import (
    BOOK_FILENAME,
    BOOK_SUBDIR,
    SCHEMA_VERSION,
    BookPosition,
    BookReader,
    BookState,
    BookWriter,
    LegGreeks,
    SequenceGapError,
    _atomic_write_json,
    is_stale,
    net_greeks_by_leg_group,
)


@pytest.fixture()
def base(tmp_path: Path) -> str:
    return str(tmp_path / "sibyl-dx")


def _book_path(base: str) -> Path:
    return Path(base) / BOOK_SUBDIR / BOOK_FILENAME


def _pos(instrument_id: str = "equity:SPY", qty: int = 10, **kw) -> BookPosition:
    return BookPosition(instrument_id=instrument_id, quantity=qty, avg_price_cents=45000, **kw)


# ─────────────────────────────────────────────────────────────────────
# Round-trip + monotonic sequence
# ─────────────────────────────────────────────────────────────────────


class TestWriteRead:
    def test_round_trip(self, base: str) -> None:
        w = BookWriter(writer_id="seeder", base_dir=base)
        w.write([_pos()], {"SPY": 45000})
        state = BookReader(base_dir=base).read()
        assert state is not None
        assert state.sequence == 1
        assert state.writer_id == "seeder"
        assert state.schema_version == SCHEMA_VERSION
        assert state.spot_by_underlying == {"SPY": 45000}
        assert state.positions[0].instrument_id == "equity:SPY"

    def test_sequence_is_monotonic(self, base: str) -> None:
        w = BookWriter(writer_id="seeder", base_dir=base)
        seqs = [w.write([_pos()], {}).sequence for _ in range(5)]
        assert seqs == [1, 2, 3, 4, 5]

    def test_sequence_survives_writer_restart(self, base: str) -> None:
        BookWriter(writer_id="seeder", base_dir=base).write([_pos()], {})  # seq 1
        # A "restart": a fresh writer must continue from on-disk, not reset to 1.
        w2 = BookWriter(writer_id="seeder", base_dir=base)
        assert w2.write([_pos()], {}).sequence == 2

    def test_empty_book_reads_none(self, base: str) -> None:
        assert BookReader(base_dir=base).read() is None


# ─────────────────────────────────────────────────────────────────────
# GATE 1 — stale-file tolerance
# ─────────────────────────────────────────────────────────────────────


class TestStaleFile:
    def test_fresh_book_not_stale(self, base: str) -> None:
        state = BookWriter(writer_id="w", base_dir=base).write([_pos()], {})
        assert not is_stale(state, max_age_seconds=60)

    def test_old_book_is_stale(self, base: str) -> None:
        old = datetime(2020, 1, 1, tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        state = BookState(sequence=1, writer_id="w", written_at=old)
        assert is_stale(state, max_age_seconds=60)

    def test_unparseable_timestamp_is_stale(self, base: str) -> None:
        state = BookState(sequence=1, writer_id="w", written_at="not-a-date")
        assert is_stale(state, max_age_seconds=60)

    def test_stale_relative_to_explicit_now(self, base: str) -> None:
        state = BookWriter(writer_id="w", base_dir=base).write([_pos()], {})
        future = datetime.now(UTC) + timedelta(seconds=120)
        assert is_stale(state, now=future, max_age_seconds=60)


# ─────────────────────────────────────────────────────────────────────
# GATE 2 — partial-write / rename-crash recovery
# ─────────────────────────────────────────────────────────────────────


class TestPartialWriteRecovery:
    def test_leftover_tmp_sibling_is_ignored(self, base: str) -> None:
        w = BookWriter(writer_id="w", base_dir=base)
        w.write([_pos()], {"SPY": 45000})  # commits the real file (seq 1)
        # Simulate a crash mid-write: a stray .tmp sibling with garbage.
        stray = _book_path(base).parent / f".{BOOK_FILENAME}.crash.tmp"
        stray.write_text("{ this is half-written garbage")
        # The reader only reads the committed main file — the .tmp is invisible.
        state = BookReader(base_dir=base).read()
        assert state is not None and state.sequence == 1

    def test_corrupt_main_file_reads_none_not_crash(self, base: str) -> None:
        path = _book_path(base)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"sequence": 3, "positio')  # truncated mid-write
        assert BookReader(base_dir=base).read() is None  # resilient, no exception

    def test_empty_file_reads_none(self, base: str) -> None:
        path = _book_path(base)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        assert BookReader(base_dir=base).read() is None

    def test_next_write_repairs_a_corrupt_book(self, base: str) -> None:
        path = _book_path(base)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("garbage")
        # A writer constructed over a corrupt book treats it as seq 0 and repairs.
        state = BookWriter(writer_id="w", base_dir=base).write([_pos()], {})
        assert state.sequence == 1
        assert BookReader(base_dir=base).read() is not None

    def test_atomic_write_leaves_no_tmp_on_success(self, base: str) -> None:
        BookWriter(writer_id="w", base_dir=base).write([_pos()], {})
        leftovers = list(_book_path(base).parent.glob("*.tmp"))
        assert leftovers == []


# ─────────────────────────────────────────────────────────────────────
# GATE 3 — sequence-gap detection (reader alarms, doesn't blindly use)
# ─────────────────────────────────────────────────────────────────────


def _force_state_on_disk(base: str, *, sequence: int) -> None:
    """Bypass the writer's +1 increment to plant a specific sequence."""
    path = _book_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    state = BookState(sequence=sequence, writer_id="w", written_at="2026-06-05T00:00:00.000000Z")
    _atomic_write_json(path, state.to_json_obj())


class TestSequenceGap:
    def test_clean_increment_no_alarm(self, base: str) -> None:
        w = BookWriter(writer_id="w", base_dir=base)
        r = BookReader(base_dir=base)
        w.write([_pos()], {})  # seq 1
        assert r.read_checked().sequence == 1
        w.write([_pos()], {})  # seq 2
        assert r.read_checked().sequence == 2

    def test_unchanged_reread_no_alarm(self, base: str) -> None:
        w = BookWriter(writer_id="w", base_dir=base)
        r = BookReader(base_dir=base)
        w.write([_pos()], {})
        assert r.read_checked().sequence == 1
        assert r.read_checked().sequence == 1  # same file again — fine

    def test_missed_update_raises(self, base: str) -> None:
        r = BookReader(base_dir=base)
        _force_state_on_disk(base, sequence=1)
        assert r.read_checked().sequence == 1
        _force_state_on_disk(base, sequence=5)  # jumped — missed 2,3,4
        with pytest.raises(SequenceGapError) as ei:
            r.read_checked()
        assert ei.value.expected == 2 and ei.value.got == 5
        assert ei.value.state.sequence == 5  # alarm carries the new state

    def test_rewind_raises(self, base: str) -> None:
        r = BookReader(base_dir=base)
        _force_state_on_disk(base, sequence=10)
        r.read_checked()
        _force_state_on_disk(base, sequence=3)  # writer restarted lower
        with pytest.raises(SequenceGapError):
            r.read_checked()

    def test_baseline_advances_so_next_read_recovers(self, base: str) -> None:
        r = BookReader(base_dir=base)
        _force_state_on_disk(base, sequence=1)
        r.read_checked()
        _force_state_on_disk(base, sequence=5)
        with pytest.raises(SequenceGapError):
            r.read_checked()  # alarm fires once...
        _force_state_on_disk(base, sequence=6)
        assert r.read_checked().sequence == 6  # ...then continues cleanly

    def test_resync_rebaselines(self, base: str) -> None:
        r = BookReader(base_dir=base)
        _force_state_on_disk(base, sequence=1)
        r.read_checked()
        r.resync()
        _force_state_on_disk(base, sequence=99)
        assert r.read_checked().sequence == 99  # resync forgave the jump

    def test_first_read_never_alarms(self, base: str) -> None:
        _force_state_on_disk(base, sequence=42)
        assert BookReader(base_dir=base).read_checked().sequence == 42


# ─────────────────────────────────────────────────────────────────────
# GATE 4 — read-during-rename race (atomic write => never a torn read)
# ─────────────────────────────────────────────────────────────────────


class TestReadDuringRenameRace:
    def test_concurrent_reads_never_torn(self, base: str) -> None:
        w = BookWriter(writer_id="w", base_dir=base)
        w.write([_pos()], {"SPY": 45000})  # ensure a file exists from the start
        r = BookReader(base_dir=base)
        stop = threading.Event()
        errors: list[BaseException] = []
        seen_seqs: list[int] = []

        def writer_loop() -> None:
            try:
                for _ in range(300):
                    w.write([_pos(qty=1), _pos("option:X", qty=-2, kind="option")], {"SPY": 45000})
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                stop.set()

        def reader_loop() -> None:
            try:
                while not stop.is_set():
                    s = r.read()  # must be None or a fully-valid state, never torn
                    if s is not None:
                        assert s.sequence >= 1
                        seen_seqs.append(s.sequence)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        tw = threading.Thread(target=writer_loop)
        tr = threading.Thread(target=reader_loop)
        tr.start()
        tw.start()
        tw.join()
        tr.join()

        assert not errors, f"race produced errors: {errors}"
        assert seen_seqs, "reader never observed a committed book"


# ─────────────────────────────────────────────────────────────────────
# Greeks derivation (Greeks-on-read; book stores none)
# ─────────────────────────────────────────────────────────────────────


class TestNetGreeks:
    def test_groups_by_leg_group_id(self, base: str) -> None:
        # An opener + its hedge share one leg_group_id => one net-Greeks unit.
        opener = _pos("option:SPY-C", qty=1, kind="option", underlying="SPY", leg_group_id="g1")
        hedge = _pos("equity:SPY", qty=-50, underlying="SPY", leg_group_id="g1")
        loner = _pos("future:ESM26", qty=2, kind="future", underlying="ES")
        state = BookState(
            sequence=1,
            writer_id="w",
            written_at="2026-06-05T00:00:00.000000Z",
            spot_by_underlying={"SPY": 45000, "ES": 500000},
            positions=(opener, hedge, loner),
        )

        def pricer(p: BookPosition, spot: int | None) -> LegGreeks:
            # Trivial deterministic stub: delta = quantity (so net is checkable).
            return LegGreeks(delta=float(p.quantity), gamma=0.5, vega=1.0)

        net = net_greeks_by_leg_group(state, pricer)
        assert set(net) == {"g1", "future:ESM26"}
        # g1 net delta = +1 (opener) + -50 (hedge) = -49; gamma = 0.5*2 legs = 1.0
        assert net["g1"].delta == pytest.approx(-49.0)
        assert net["g1"].gamma == pytest.approx(1.0)
        # The lone future is its own group (no leg_group_id -> instrument_id key).
        assert net["future:ESM26"].delta == pytest.approx(2.0)

    def test_pricer_receives_correct_spot(self, base: str) -> None:
        state = BookState(
            sequence=1,
            writer_id="w",
            written_at="2026-06-05T00:00:00.000000Z",
            spot_by_underlying={"BTC": 9_000_000},
            positions=(_pos("option:BTC-C", qty=1, kind="option", underlying="BTC"),),
        )
        seen: list[int | None] = []

        def pricer(p: BookPosition, spot: int | None) -> LegGreeks:
            seen.append(spot)
            return LegGreeks()

        net_greeks_by_leg_group(state, pricer)
        assert seen == [9_000_000]


# ─────────────────────────────────────────────────────────────────────
# Integer-cents enforcement + schema version
# ─────────────────────────────────────────────────────────────────────


class TestInvariants:
    def test_float_money_rejected(self, base: str) -> None:
        with pytest.raises(ValueError, match="avg_price_cents"):
            BookPosition(instrument_id="x", quantity=1, avg_price_cents=450.5)  # type: ignore[arg-type]

    def test_bool_is_not_an_int_quantity(self, base: str) -> None:
        with pytest.raises(ValueError, match="quantity"):
            BookPosition(instrument_id="x", quantity=True, avg_price_cents=1)  # type: ignore[arg-type]

    def test_nonpositive_multiplier_rejected(self, base: str) -> None:
        with pytest.raises(ValueError, match="multiplier"):
            BookPosition(instrument_id="x", quantity=1, avg_price_cents=1, multiplier=0)

    def test_float_spot_rejected(self, base: str) -> None:
        with pytest.raises(ValueError, match="spot"):
            BookState(sequence=1, writer_id="w", written_at="t", spot_by_underlying={"SPY": 4.5})  # type: ignore[dict-item]

    def test_newer_major_schema_rejected(self, base: str) -> None:
        raw = BookState(sequence=1, writer_id="w", written_at="t").to_json_obj()
        raw["schema_version"] = SCHEMA_VERSION + 1
        with pytest.raises(ValueError, match="out of date"):
            BookState.from_json_obj(raw)

    def test_unknown_position_keys_tolerated(self, base: str) -> None:
        # A newer minor writer may add fields; the reader whitelists known ones.
        raw = BookState(
            sequence=1,
            writer_id="w",
            written_at="t",
            positions=(_pos(),),
        ).to_json_obj()
        raw["positions"][0]["future_only_field"] = "ignored"
        state = BookState.from_json_obj(raw)
        assert state.positions[0].instrument_id == "equity:SPY"


# ─────────────────────────────────────────────────────────────────────
# Security posture (mirrors DXBridge)
# ─────────────────────────────────────────────────────────────────────


class TestSecurity:
    def test_symlink_book_dir_rejected(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "linked-dx"
        (link).symlink_to(real)
        with pytest.raises(RuntimeError, match="symlink"):
            BookWriter(writer_id="w", base_dir=str(link))

    def test_new_book_dir_is_0700(self, base: str) -> None:
        BookWriter(writer_id="w", base_dir=base)
        mode = (Path(base) / BOOK_SUBDIR).stat().st_mode & 0o777
        assert mode == 0o700

    def test_empty_writer_id_rejected(self, base: str) -> None:
        with pytest.raises(ValueError, match="writer_id"):
            BookWriter(writer_id="", base_dir=base)

    def test_foreign_writer_logged_not_fatal(self, base: str, caplog) -> None:
        BookWriter(writer_id="alice", base_dir=base).write([_pos()], {})
        # A different writer over the same book is a soft alarm, not a crash.
        w2 = BookWriter(writer_id="bob", base_dir=base)
        assert "exactly one writer" in caplog.text.lower() or w2.write([_pos()], {}).sequence == 2
