"""Tests for the observe-only producer-liveness (dead-producer) check.

RCA carry-forwards #3/#4 (``docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md``):
a measurement panel that only counts ACCRUED rows reads green while the thing
producing them is dead — a flat NAV keeps emitting ``0.0`` returns forever, so
freshness/maturity/cardinality all PASS on a corpse. "Dead" is defined on BOTH
signals the RCA names (zero mark-delta AND zero orders over N days), and the
verdict is a FLAG a human reads: a reboot mimics producer death and §8
termination is irreversible, so this check never escalates to ``fail`` and never
acts.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.measurement_health import (
    DEAD_PRODUCER_WINDOW_BDAYS,
    MeasurementHealthReport,
    ProducerLiveness,
    _minus_business_days,
    collect_producer_liveness,
    evaluate_producer_liveness,
    measurement_health,
)

# A Friday, so the 5-business-day window starts on the preceding Friday and the
# in-window business days are Mon 08-10 … Fri 08-14 (the weekend is skipped).
_NOW = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)
_WINDOW_START = date(2026, 8, 7)
# Window END = the run date. Required (never defaulted): an unbounded window lets
# one future-dated row read as vigorous life on a producer that has not moved.
_WINDOW_END = _NOW.date()
_IN_WINDOW = ["2026-08-10", "2026-08-11", "2026-08-12", "2026-08-13", "2026-08-14"]


class _EmptyDb:
    """Every measurement-health read returns no rows, so the report's status is
    decided SOLELY by the liveness section (today: no section ⇒ ``pass``)."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        return []


def _seed_history(sleeves_dir: Path, strategy: str, points: list[tuple[str, int]]) -> Path:
    sleeves_dir.mkdir(parents=True, exist_ok=True)
    p = sleeves_dir / f"history_{strategy}.jsonl"
    p.write_text("".join(json.dumps({"date": d, "nav_cents": nav}) + "\n" for d, nav in points))
    return p


def _seed_trades(data_dir: Path, entries: list[dict[str, Any]]) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    p = data_dir / "options_trades.jsonl"
    p.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return p


def _traded_then_flat(nav: int) -> list[tuple[str, int]]:
    """A history with PRIOR MOVEMENT that then goes flat across the window.

    This is the genuine dead-producer shape. A history that is CONSTANT across
    its whole lifetime is a different state — seeded but never traded — and is
    deliberately ``info``, so a fixture without prior movement cannot express
    "this producer died".
    """
    # A RELATIVE step, not a fixed 50_000c: the absolute form made
    # _traded_then_flat(5) produce a NAV of -49_995 cents, an impossible sleeve
    # state used as a fixture for ordinary behaviour. Nothing asserted on it, so
    # nothing failed — which is exactly how a nonsense fixture survives.
    return [("2026-07-01", max(1, nav // 2)), ("2026-07-02", nav)]


def _trade(strategy: str, ts_date: str, status: str = "filled") -> dict[str, Any]:
    return {
        "timestamp": f"{ts_date}T15:04:05+00:00",
        "strategy": strategy,
        "status": status,
        "filled_quantity": 1,
    }


# ── Window arithmetic: the literals above are DERIVED, not hand-asserted ────


def test_window_start_literal_matches_the_business_day_arithmetic() -> None:
    """``_WINDOW_START`` is a hand-written literal every other test trusts; if it
    is never compared against the function that computes it in production, the
    whole file pins the fixture instead of the arithmetic."""
    assert _minus_business_days(_NOW.date(), DEAD_PRODUCER_WINDOW_BDAYS) == _WINDOW_START


def test_minus_business_days_skips_weekends_including_from_a_monday_anchor() -> None:
    """A Monday anchor is where weekend-skipping actually bites: the 5-day walk
    back crosses BOTH weekend days, so an off-by-one in the ``weekday() < 5``
    predicate (Saturday counted as a business day) lands a day late."""
    friday, saturday, sunday, monday = (
        date(2026, 8, 14),
        date(2026, 8, 15),
        date(2026, 8, 16),
        date(2026, 8, 17),
    )
    assert (friday.weekday(), saturday.weekday(), sunday.weekday(), monday.weekday()) == (
        4,
        5,
        6,
        0,
    )
    # Mon 08-17 back 5 business days: Fri 14, Thu 13, Wed 12, Tue 11, Mon 10 —
    # the 15th/16th are skipped, so counting Saturday would stop at the 11th.
    assert _minus_business_days(monday, 5) == date(2026, 8, 10)
    # Fri 08-14 back 5: Thu 13, Wed 12, Tue 11, Mon 10, Fri 07 (weekend skipped).
    assert _minus_business_days(friday, 5) == date(2026, 8, 7)
    # A single step off a Monday lands on the preceding Friday, never Sunday.
    assert _minus_business_days(monday, 1) == friday
    # Anchored ON a weekend day the walk still terminates on business days only.
    assert _minus_business_days(sunday, 1) == friday


# ── Pure evaluator: "dead" needs BOTH signals ────────────────────────────────


def test_flat_nav_and_no_orders_is_flagged_dead() -> None:
    """A producer that WAS moving and has gone flat with no orders — the RCA case.

    The fixture carries pre-window MOVEMENT on purpose. A history that is constant
    across its whole lifetime is a different state (never started; see
    ``test_a_producer_that_never_moved_since_inception_is_idle_not_dead``), and on
    2026-08-16 that was 8 of the 11 live arms — a fixture without prior movement
    cannot tell the two apart.
    """
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[("2026-07-01", 950_000), ("2026-07-02", 1_000_000)]
        + [(d, 1_000_000) for d in [_WINDOW_START.isoformat(), *_IN_WINDOW]],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "warn"
    assert r.nav_delta_cents == 0
    assert r.orders_in_window == 0
    assert r.nav_points_in_window == 5
    assert "0" in r.note and "order" in r.note


def test_a_producer_that_never_moved_since_inception_is_idle_not_dead() -> None:
    """Seeded but never traded is a deployment state, not a producer death.

    Measured on gmk 2026-08-16, the first live run of this check: 8 of 11 arms sat
    at EXACTLY ``CAPITAL_BASE_CENTS`` with a lifetime NAV range of 0 and 29 rows
    still appending daily — their writer is demonstrably alive; the strategy simply
    never started. Flagging them ``warn`` makes 8 of 11 rows false alarms, and an
    instrument that cries wolf across the fleet gets muted — at which point a REAL
    death (butterfly, which moved 3,579,250c before wedging) no longer moves the
    headline either. "Never produced anything" is nothing to attest: ``info``.
    """
    r = evaluate_producer_liveness(
        producer="iron_condor",
        nav_points=[(d, 1_000_000) for d in ["2026-07-20", _WINDOW_START.isoformat(), *_IN_WINDOW]],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "info", f"a never-started arm was flagged {r.status!r}"
    assert "never" in r.note.lower()


def test_a_dead_WRITER_still_warns_even_if_it_never_moved() -> None:
    """The idle carve-out must not swallow a stopped writer.

    No row since ``window_start`` means the unit/timer itself may be dead, which is
    actionable regardless of whether the strategy ever traded.
    """
    r = evaluate_producer_liveness(
        producer="iron_condor",
        nav_points=[("2026-07-20", 1_000_000), ("2026-07-21", 1_000_000)],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "warn"
    assert "no NAV point" in r.note


def test_flat_nav_but_orders_placed_is_alive() -> None:
    """A sleeve that is legitimately FLAT but still trading is not dead."""
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[(d, 1_000_000) for d in [_WINDOW_START.isoformat(), *_IN_WINDOW]],
        orders_in_window=3,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "pass"
    assert r.nav_delta_cents == 0
    assert r.orders_in_window == 3
    assert "3 order" in r.note


def test_moving_nav_without_orders_is_alive() -> None:
    """A sleeve holding a position it does not re-trade still marks — alive."""
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[(_WINDOW_START.isoformat(), 1_000_000), ("2026-08-12", 1_000_001)],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "pass"
    assert r.nav_delta_cents == 1


def test_writer_stopped_is_flagged_and_distinguishable_from_flat() -> None:
    """A dead WRITER and a dead STRATEGY send an operator to different places."""
    stopped = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[("2026-08-05", 1_000_000), ("2026-08-06", 1_000_000)],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    flat = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[(d, 1_000_000) for d in [_WINDOW_START.isoformat(), *_IN_WINDOW]],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert stopped.status == "warn"
    assert stopped.nav_points_in_window == 0
    assert stopped.last_nav_date == "2026-08-06"
    assert stopped.note != flat.note
    assert "no NAV point" in stopped.note


def test_no_parseable_history_is_info_never_pass() -> None:
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "info"
    assert r.nav_delta_cents is None
    assert r.last_nav_date is None


def test_unmeasurable_orders_is_info_never_warn_or_pass() -> None:
    """Half the evidence can neither condemn a producer nor clear it."""
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[(d, 1_000_000) for d in [_WINDOW_START.isoformat(), *_IN_WINDOW]],
        orders_in_window=None,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.status == "info"
    assert r.status not in {"pass", "warn"}
    assert r.orders_in_window is None
    # A MOVING mark is positive proof of life on its own, so an unmeasurable
    # order count cannot drag it down to "unknown".
    alive = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[(_WINDOW_START.isoformat(), 1_000_000), ("2026-08-12", 999_999)],
        orders_in_window=None,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert alive.status == "pass"


def test_dead_producer_is_never_a_fail() -> None:
    """FLAG, never condemn: a reboot mimics producer death and §8 termination
    is irreversible, so this check hands a human a flag and stops there."""
    cases = [
        evaluate_producer_liveness(
            producer="p",
            nav_points=_traded_then_flat(5)
            + [(d, 5) for d in [_WINDOW_START.isoformat(), *_IN_WINDOW]],
            orders_in_window=0,
            window_start=_WINDOW_START,
            window_end=_WINDOW_END,
        ),
        evaluate_producer_liveness(
            producer="p",
            nav_points=[("2026-08-05", 5)],
            orders_in_window=0,
            window_start=_WINDOW_START,
            window_end=_WINDOW_END,
        ),
        evaluate_producer_liveness(
            producer="p",
            nav_points=[],
            orders_in_window=None,
            window_start=_WINDOW_START,
            window_end=_WINDOW_END,
        ),
    ]
    assert [c.status for c in cases] == ["warn", "warn", "info"]
    assert all(c.status != "fail" for c in cases)


def test_pre_window_baseline_counts_toward_mark_delta() -> None:
    """A single in-window point is not evidence of flatness — it has to be
    diffed against the last point BEFORE the window."""
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[("2026-08-04", 100), ("2026-08-12", 250)],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.nav_delta_cents == 150
    assert r.status == "pass"


def test_nav_delta_is_integer_cents() -> None:
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[("2026-08-04", 1_000_000), ("2026-08-12", 1_000_007)],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert type(r.nav_delta_cents) is int
    assert r.nav_delta_cents == 7


def test_a_round_tripping_nav_is_a_MOVING_mark_not_a_flat_one() -> None:
    """The delta is the RANGE over the window, not first-vs-last.

    A producer whose NAV moved and came back is unambiguously alive: the writer
    ran and the position re-marked every day. An endpoint difference reads 0
    there and condemns it — the one shape every monotonic fixture hides.
    """
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[
            (_WINDOW_START.isoformat(), 1_000_000),
            ("2026-08-10", 1_000_000),
            ("2026-08-11", 1_050_000),
            ("2026-08-12", 1_000_000),  # back to where it started
        ],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    assert r.nav_delta_cents == 50_000
    assert r.status == "pass"


def test_out_of_order_nav_lines_are_sorted_before_the_window_is_cut() -> None:
    """An append-only history is not guaranteed chronological (a back-fill, a
    replayed run). Both the pre-window BASELINE and ``last_nav_date`` are
    positional reads off the parsed list, so without the sort a producer is
    judged against whichever line happened to be written last.
    """
    r = evaluate_producer_liveness(
        producer="butterfly",
        nav_points=[
            ("2026-08-10", 1_000_000),
            ("2026-08-12", 1_000_000),
            ("2026-08-07", 1_000_000),  # the true baseline (on the boundary)
            ("2026-08-06", 900_000),  # older, but written last
        ],
        orders_in_window=0,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
    )
    # Unsorted, the baseline would be the 08-06 point (900_000), fabricating a
    # 100_000c "move" on a flat sleeve, and last_nav_date would read 2026-08-06.
    assert r.last_nav_date == "2026-08-12"
    assert r.nav_delta_cents == 0
    assert r.status == "warn"


# ── Collector: per-producer order attribution, fail-soft, read-only ─────────


def test_collect_counts_orders_per_strategy_not_globally(tmp_path: Path) -> None:
    """One sleeve trading must not make every other sleeve unflaggable — the
    defect in the digest's global trade-log-mtime signal."""
    data = tmp_path / "data"
    sleeves = data / "sleeves"
    _seed_history(sleeves, "alpha", [(d, 1_000_000) for d in [*_IN_WINDOW]])
    _seed_history(
        sleeves, "beta", _traded_then_flat(2_000_000) + [(d, 2_000_000) for d in [*_IN_WINDOW]]
    )
    _seed_trades(data, [_trade("alpha", "2026-08-12")])

    rows = {r.producer: r for r in collect_producer_liveness(data, now=_NOW)}
    assert rows["alpha"].status == "pass"
    assert rows["alpha"].orders_in_window == 1
    assert rows["beta"].status == "warn"
    assert rows["beta"].orders_in_window == 0


def test_collect_ignores_orders_outside_the_window(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_history(
        data / "sleeves",
        "alpha",
        _traded_then_flat(1_000_000) + [(d, 1_000_000) for d in [*_IN_WINDOW]],
    )
    _seed_trades(data, [_trade("alpha", "2026-07-30")])

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.status == "warn"
    assert row.orders_in_window == 0


def test_the_nav_and_order_windows_share_one_boundary(tmp_path: Path) -> None:
    """``window_start`` itself is PRE-window on both sides.

    The NAV side treats a point stamped ON the boundary as the pre-window
    baseline (``d > window_start``); the order side must agree (``stamped <=
    window_start`` is excluded). Two windows one day apart would let an order
    that predates the NAV baseline clear a producer the mark-delta condemns.
    """
    data = tmp_path / "data"
    _seed_history(
        data / "sleeves",
        "alpha",
        _traded_then_flat(1_000_000)
        + [(_WINDOW_START.isoformat(), 1_000_000), *[(d, 1_000_000) for d in _IN_WINDOW]],
    )
    _seed_trades(data, [_trade("alpha", _WINDOW_START.isoformat())])

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.window_start == _WINDOW_START.isoformat()
    # The boundary order is OUTSIDE the window, so the producer stays flagged.
    assert row.orders_in_window == 0
    assert row.status == "warn"
    # …and the boundary NAV point is the baseline, not an in-window point.
    assert row.nav_points_in_window == len(_IN_WINDOW)


def test_collect_counts_orders_of_any_status_not_just_filled(tmp_path: Path) -> None:
    """An order that ERRORED still proves the producer TRIED to trade, which is
    the liveness question. Counting only fills would flag a strategy whose
    orders are all being rejected — a live producer with a broken venue."""
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "alpha", [(d, 1_000_000) for d in _IN_WINDOW])
    _seed_trades(
        data,
        [
            _trade("alpha", "2026-08-11", status="errored"),
            _trade("alpha", "2026-08-12", status="canceled"),
        ],
    )

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.orders_in_window == 2
    assert row.status == "pass"


def test_collect_unreadable_trade_log_is_unmeasurable_never_zero_orders(tmp_path: Path) -> None:
    """A read failure must not be laundered into evidence of silence.

    Driven through the COLLECTOR, not by handing the pure evaluator a literal
    ``None``: a value passed is not a value used, and the ``except`` arm is
    exactly where "unreadable" could silently become "no orders" — which,
    against a flat mark, is the difference between ``info`` and condemning a
    producer we never measured.
    """
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "alpha", [(d, 1_000_000) for d in _IN_WINDOW])
    # A DIRECTORY where the trade log belongs: it `exists()`, so the definitive
    # "missing ⇒ zero" path is bypassed, and opening it raises IsADirectoryError
    # (an OSError). Unlike chmod 000 this is not a no-op when running as root.
    (data / "options_trades.jsonl").mkdir(parents=True)

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.orders_in_window is None
    assert row.status == "info"
    assert row.status != "warn"


def test_collect_enumerates_only_history_files(tmp_path: Path) -> None:
    """``data/sleeves/`` is a shared directory. A widened glob would mint a
    phantom producer out of any sibling JSONL and then flag it as dead."""
    data = tmp_path / "data"
    sleeves = data / "sleeves"
    _seed_history(sleeves, "alpha", [(d, 1_000_000) for d in _IN_WINDOW])
    (sleeves / "returns_alpha.jsonl").write_text(
        json.dumps({"date": "2026-08-12", "return": 0.0}) + "\n"
    )
    _seed_trades(data, [_trade("alpha", "2026-08-12")])

    rows = collect_producer_liveness(data, now=_NOW)
    assert [r.producer for r in rows] == ["alpha"]


def test_collect_is_read_only(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "alpha", [(d, 1_000_000) for d in [*_IN_WINDOW]])
    _seed_trades(data, [_trade("alpha", "2026-08-12")])

    def snapshot() -> set[tuple[str, int, int]]:
        return {
            (str(p.relative_to(tmp_path)), p.stat().st_size, p.stat().st_mtime_ns)
            for p in tmp_path.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    collect_producer_liveness(data, now=_NOW)
    assert snapshot() == before


def test_collect_fail_soft_on_corrupt_artifacts(tmp_path: Path) -> None:
    data = tmp_path / "data"
    sleeves = data / "sleeves"
    sleeves.mkdir(parents=True)
    (sleeves / "history_alpha.jsonl").write_text(
        "\n".join(
            [
                "{not json",
                json.dumps({"date": "2026-08-10"}),  # no nav_cents
                json.dumps({"date": "2026-08-11", "nav_cents": 100}),
                json.dumps({"date": "2026-08-12", "nav_cents": 400}),
            ]
        )
        + "\n"
    )
    (data / "options_trades.jsonl").write_text(
        "\n".join(["{nope", "123", json.dumps(_trade("alpha", "2026-08-12"))]) + "\n"
    )

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.status == "pass"
    assert row.nav_delta_cents == 300
    assert row.orders_in_window == 1


def test_collect_missing_sleeves_dir_is_info_not_silence(tmp_path: Path) -> None:
    """No producers found is an UN-RUN check, not a pass — silence here is
    exactly how the panel comes to attest liveness it never measured."""
    data = tmp_path / "data"
    data.mkdir()

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.status == "info"
    assert row.nav_delta_cents is None
    assert "sleeves" in row.note


def test_collect_empty_sleeves_dir_is_info_not_silence(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "sleeves").mkdir(parents=True)

    (row,) = collect_producer_liveness(data, now=_NOW)
    assert row.status == "info"


# ── Report wiring: "green" has to attest liveness, not just accrual ─────────


def test_report_dead_producer_turns_overall_status_warn(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "butterfly", [("2026-01-05", 1_000_000)])

    report = measurement_health(_EmptyDb(), project_root=tmp_path)
    assert isinstance(report, MeasurementHealthReport)
    assert report.status == "warn"
    assert [r.producer for r in report.producer_liveness] == ["butterfly"]
    assert report.producer_liveness[0].status == "warn"


def test_report_live_producer_stays_pass(tmp_path: Path) -> None:
    """The honest green: accrual AND a producer that is still producing."""
    today = datetime.now(UTC).date().isoformat()
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "butterfly", [("2026-01-05", 1_000_000), (today, 1_000_500)])

    report = measurement_health(_EmptyDb(), project_root=tmp_path)
    assert report.status == "pass"
    assert report.producer_liveness[0].status == "pass"


def test_report_evaluates_liveness_even_when_db_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PG outage must not blind a filesystem-backed attestation."""
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "butterfly", [("2026-01-05", 1_000_000)])
    monkeypatch.setattr("sibyl.monitoring.measurement_health._get_db", lambda: None)

    report = measurement_health(None, project_root=tmp_path)
    assert report.degraded is True
    assert report.producer_liveness
    assert report.producer_liveness[0].status == "warn"
    assert report.status == "warn"


def test_db_outage_with_a_HEALTHY_producer_is_info_never_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The degraded report's status floor.

    With the DB down, every ledger-derived invariant is UN-RUN. The liveness
    section alone can read ``pass``, and returning that as the headline would
    attest a measurement health nothing measured — so the degraded branch seeds
    ``info`` and the producer verdict can only make it worse, never better. The
    existing outage test uses a DEAD producer, where ``warn`` masks the seed.
    """
    today = datetime.now(UTC).date().isoformat()
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "butterfly", [("2026-01-05", 1_000_000), (today, 1_000_500)])
    monkeypatch.setattr("sibyl.monitoring.measurement_health._get_db", lambda: None)

    report = measurement_health(None, project_root=tmp_path)
    assert report.degraded is True
    assert report.producer_liveness[0].status == "pass"
    assert report.status == "info"


def test_report_resolves_the_data_dir_when_no_root_is_supplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production caller passes NO arguments, so a liveness section that
    only runs when a root is handed in would never run at all — RCA #4 rebuilt
    one refactor later."""
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "butterfly", [("2026-01-05", 1_000_000)])
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))

    report = measurement_health(_EmptyDb())
    assert [r.producer for r in report.producer_liveness] == ["butterfly"]
    assert report.status == "warn"


def test_producer_liveness_to_dict_carries_raw_measured_values(tmp_path: Path) -> None:
    """A verdict must ship the numbers it was derived from, so an operator can
    second-guess it without re-deriving them by hand."""
    data = tmp_path / "data"
    _seed_history(data / "sleeves", "butterfly", [("2026-01-05", 1_000_000)])

    payload = measurement_health(_EmptyDb(), project_root=tmp_path).to_dict()
    row = payload["producer_liveness"][0]
    assert set(row) == {
        "producer",
        "nav_points_in_window",
        "nav_delta_cents",
        "orders_in_window",
        "last_nav_date",
        "window_start",
        "status",
        "note",
    }
    assert row["producer"] == "butterfly"
    assert row["last_nav_date"] == "2026-01-05"


def test_liveness_window_matches_the_incident_digest_window() -> None:
    """Two hand-maintained windows for ONE signal is the drift class
    ``aged_open_predicate`` was consolidated to kill. The digest and this panel
    judge the same producers; they must not disagree about the window."""
    from sibyl.monitoring import incident_digest

    assert DEAD_PRODUCER_WINDOW_BDAYS == incident_digest._DEAD_PRODUCER_BDAYS


def test_producer_liveness_is_frozen() -> None:
    r = ProducerLiveness(
        producer="p",
        nav_points_in_window=0,
        nav_delta_cents=None,
        orders_in_window=None,
        last_nav_date=None,
        window_start=_WINDOW_START.isoformat(),
        status="info",
        note="n/a",
    )
    with pytest.raises(Exception):
        r.status = "pass"  # type: ignore[misc]


# ── Report-layer fail-closed (verifier finding, 2026-08-16) ────────────────


def test_collector_failure_is_info_not_silence_at_the_REPORT_layer(tmp_path, monkeypatch):
    """A collector RAISE must not leave the headline green.

    The collector's own "no producers found is not a pass" invariant was pinned
    one layer too low: the report's ``except`` left ``producer_liveness=[]``,
    which contributes no status, so ``_worst`` never saw the un-run check. An
    append-only history can reach this for real -- ``json.loads`` accepts bare
    ``Infinity`` and ``int(float('inf'))`` raises OverflowError, which is outside
    ``_nav_points``'s caught tuple.
    """
    from sibyl.monitoring import measurement_health as mh

    sleeves = tmp_path / "data" / "sleeves"
    sleeves.mkdir(parents=True)
    (sleeves / "history_butterfly.jsonl").write_text(
        '{"date": "2026-08-12", "nav_cents": Infinity}\n'
    )

    report = mh.measurement_health(db=None, project_root=tmp_path)

    assert report.producer_liveness, "a collector failure must still emit a row"
    assert report.status != "pass", (
        f"un-run liveness check reported {report.status!r} -- an un-run check is never a pass"
    )


def test_a_future_dated_nav_row_cannot_resurrect_a_DEAD_producer(tmp_path):
    """The window has no upper bound, so one bad row flips warn -> pass.

    A corpse is flagged by a ZERO mark-delta. A single ``2099-01-01`` row -- a
    clock skew, a bad backfill, a fat-fingered append -- manufactures an enormous
    delta and reads as vigorous life. False-green is the one direction this check
    must never fail in, so a row from the future is unmeasurable, not evidence.
    """
    from sibyl.monitoring import measurement_health as mh

    sleeves = tmp_path / "data" / "sleeves"
    _seed_history(
        sleeves,
        "corpse",
        [(d, 100_000) for d in _IN_WINDOW] + [("2099-01-01", 999_099_999)],
    )

    rows = mh.collect_producer_liveness(sleeves.parent, now=_NOW)

    assert [r.producer for r in rows] == ["corpse"]
    assert rows[0].status != "pass", (
        f"a future-dated row lifted a flat, order-less producer to {rows[0].status!r}"
    )


def test_a_future_dated_ORDER_does_not_count_as_in_window_activity(tmp_path):
    """Same open-ended-window defect on the orders leg."""
    from sibyl.monitoring import measurement_health as mh

    sleeves = tmp_path / "data" / "sleeves"
    _seed_history(sleeves, "corpse", [(d, 100_000) for d in _IN_WINDOW])
    _seed_trades(
        sleeves.parent,
        [{"timestamp": "2099-01-01T12:00:00+00:00", "strategy": "corpse", "status": "filled"}],
    )

    rows = mh.collect_producer_liveness(sleeves.parent, now=_NOW)

    assert rows[0].orders_in_window != 1, (
        "an order dated 2099 was counted as activity inside a 5-business-day window"
    )


class _BrokenDb:
    """REACHABLE but broken: every read raises, so each section's own try/except
    records an error and yields nothing. Distinct from ``db=None`` (unreachable),
    which returns early on its own path."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        raise RuntimeError("relation does not exist")


def test_a_broken_db_never_reads_green_even_when_every_producer_is_HEALTHY(tmp_path):
    """Errors must floor the headline, and liveness must not be able to lift it.

    Before liveness existed, a reachable-but-broken DB left ``statuses`` empty, so
    the ``("info" if errors else "pass")`` fallback floored the report at ``info``.
    Folding liveness in unconditionally makes ``statuses`` non-empty, so a healthy
    producer's ``pass`` becomes ``_worst([...])`` and the errors stop being
    consulted at all -- a green headline over a wholly unread report.
    """
    from sibyl.monitoring import measurement_health as mh

    # measurement_health() reads the REAL clock (no now= injection at this
    # entry point), so the healthy fixture must be healthy relative to
    # TODAY — hardcoded dates here rotted at the 2026-08-21 UTC rollover
    # and redded every PR (caught on PR #1930's CI).
    today = datetime.now(UTC).date()
    recent: list[str] = []
    d = today
    while len(recent) < 5:
        if d.weekday() < 5:
            recent.append(d.isoformat())
        d -= timedelta(days=1)
    recent.reverse()
    sleeves = tmp_path / "data" / "sleeves"
    _seed_history(sleeves, "alpha", [(d, 100_000 + i) for i, d in enumerate(recent)])

    report = mh.measurement_health(db=_BrokenDb(), project_root=tmp_path)

    assert report.errors, "the broken reads must be recorded"
    assert report.degraded is True
    assert [p.status for p in report.producer_liveness] == ["pass"], (
        "fixture must be a HEALTHY producer, else warn masks the floor"
    )
    assert report.status == "info", (
        f"headline {report.status!r} over {len(report.errors)} failed reads -- "
        "an un-run check is never a pass"
    )
