"""Unit tests for the Festina composite-level IC backtest harness."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.backtesting.festina_ic_backtest import (
    CompositeICRow,
    aggregate,
    composite_rank_ic,
    universe_hash,
)

T0 = datetime(2026, 1, 15, 0, 0, 0, tzinfo=UTC)


class _FakeStore:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self._frames = frames

    def load_prices(self, ticker: str):
        return self._frames.get(ticker)


def _flat(start: datetime, n: int, close: float) -> pd.DataFrame:
    dates = [start + timedelta(days=i) for i in range(n)]
    return pd.DataFrame({"date": dates, "close": [close] * n})


def _path(start: datetime, n: int, total_return: float) -> pd.DataFrame:
    """Smoothly compound to total_return over n-1 steps from 100."""
    if n <= 1:
        return pd.DataFrame({"date": [start], "close": [100.0]})
    daily = math.pow(1.0 + total_return, 1.0 / (n - 1)) - 1.0
    dates = [start + timedelta(days=i) for i in range(n)]
    closes = [100.0 * (1.0 + daily) ** i for i in range(n)]
    return pd.DataFrame({"date": dates, "close": closes})


def _run(run_id: int, run_at: datetime, scores: dict[str, dict]) -> dict:
    return {"run_id": run_id, "run_at": run_at, "scores": scores}


def _score(composite: float) -> dict:
    return {"composite": composite, "by_source": {}}


class TestPositiveIC:
    def test_aligned_signal_yields_positive_ic(self):
        # Higher composite → higher realized excess return.
        runs = [
            _run(
                1,
                T0,
                {
                    "AAPL": _score(0.8),  # strongest
                    "MSFT": _score(0.4),
                    "XOM": _score(-0.6),  # weakest
                },
            )
        ]
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, total_return=0.15),
                "MSFT": _path(T0, 91, total_return=0.05),
                "XOM": _path(T0, 91, total_return=-0.10),
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert len(rows) == 1
        row = rows[0]
        assert row.n_tickers == 3
        # Perfect rank alignment → IC = 1.0
        assert row.rank_ic == pytest.approx(1.0)
        assert row.hit_rate == pytest.approx(1.0)


class TestInvertedIC:
    def test_inverted_signal_yields_negative_ic(self):
        runs = [
            _run(
                1,
                T0,
                {
                    "AAPL": _score(0.8),  # strongest signal but worst return
                    "XOM": _score(-0.6),  # weakest signal but best return
                },
            )
        ]
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, total_return=-0.10),
                "XOM": _path(T0, 91, total_return=0.15),
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert rows[0].rank_ic == pytest.approx(-1.0)


class TestCohortSize:
    def test_single_ticker_run_has_none_ic(self):
        runs = [_run(1, T0, {"AAPL": _score(0.5)})]
        store = _FakeStore({"AAPL": _path(T0, 91, 0.10), "SPY": _flat(T0, 91, 400.0)})
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert len(rows) == 1
        assert rows[0].n_tickers == 1
        assert rows[0].rank_ic is None  # cross-sectional IC undefined for n<2
        assert rows[0].mean_composite == pytest.approx(0.5)

    def test_run_with_no_forward_data_has_zero_cohort(self):
        runs = [_run(1, T0, {"AAPL": _score(0.5), "MSFT": _score(0.3)})]
        # SPY missing → forward returns all None → empty cohort
        store = _FakeStore({"AAPL": _path(T0, 91, 0.1), "MSFT": _path(T0, 91, 0.1)})
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert len(rows) == 1
        assert rows[0].n_tickers == 0
        assert rows[0].rank_ic is None


class TestRunsWithoutScores:
    def test_skips_runs_with_empty_scores(self):
        runs = [
            _run(1, T0, {}),  # empty scores
            _run(2, T0 + timedelta(days=7), {"AAPL": _score(0.5)}),
        ]
        store = _FakeStore({"AAPL": _path(T0, 200, 0.1), "SPY": _flat(T0, 200, 400.0)})
        rows = list(composite_rank_ic(runs, store))
        # Only run 2 emits.
        assert len(rows) == 1
        assert rows[0].run_id == 2


class TestStringRunAt:
    def test_string_run_at_parsed(self):
        runs = [_run(1, T0.isoformat(), {"AAPL": _score(0.5), "MSFT": _score(0.3)})]
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, 0.10),
                "MSFT": _path(T0, 91, 0.05),
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert rows[0].run_at == T0


class TestHitRate:
    def test_hit_rate_excludes_zero_composites(self):
        # AAPL composite 0 → can't claim a hit; MSFT and XOM are real calls.
        runs = [
            _run(
                1,
                T0,
                {
                    "AAPL": _score(0.0),
                    "MSFT": _score(0.5),  # +signal
                    "XOM": _score(-0.5),  # -signal
                },
            )
        ]
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, 0.05),
                "MSFT": _path(T0, 91, 0.10),  # +ret → MSFT hit
                "XOM": _path(T0, 91, -0.10),  # -ret → XOM hit
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        # 2 calls (MSFT, XOM), both hit → 1.0. Zero-composite AAPL excluded.
        assert rows[0].hit_rate == pytest.approx(1.0)

    def test_all_zero_composites_yield_none_hit_rate(self):
        runs = [_run(1, T0, {"AAPL": _score(0.0), "MSFT": _score(0.0)})]
        store = _FakeStore(
            {"AAPL": _path(T0, 91, 0.05), "MSFT": _path(T0, 91, 0.05), "SPY": _flat(T0, 91, 400.0)}
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert rows[0].hit_rate is None


class TestAggregate:
    def test_aggregate_computes_ir(self):
        rows = [
            CompositeICRow(
                run_id=i,
                run_at=T0 + timedelta(days=i * 7),
                horizon_days=90,
                benchmark="SPY",
                n_tickers=10,
                rank_ic=ic,
                mean_composite=0.0,
                mean_excess=0.0,
                hit_rate=0.6,
            )
            for i, ic in enumerate([0.10, 0.12, 0.08, 0.15, 0.11])
        ]
        summary = aggregate(rows)
        assert summary.n_runs == 5
        assert summary.mean_ic == pytest.approx(0.112, abs=1e-3)
        assert summary.ic_stdev is not None
        assert summary.ic_ir is not None
        assert summary.ic_ir > 0  # mean is positive
        assert summary.total_observations == 50

    def test_aggregate_skips_none_ics(self):
        rows = [
            CompositeICRow(1, T0, 90, "SPY", 1, None, 0.0, 0.0, None),  # cohort=1
            CompositeICRow(2, T0, 90, "SPY", 5, 0.10, 0.0, 0.0, 0.6),
            CompositeICRow(3, T0, 90, "SPY", 5, 0.20, 0.0, 0.0, 0.7),
        ]
        summary = aggregate(rows)
        assert summary.n_runs == 2  # only the two with valid IC
        assert summary.mean_ic == pytest.approx(0.15)
        assert summary.total_observations == 11  # 1+5+5

    def test_aggregate_empty(self):
        summary = aggregate([])
        assert summary.n_runs == 0
        assert summary.mean_ic is None
        assert summary.ic_stdev is None
        assert summary.ic_ir is None
        assert summary.total_observations == 0

    def test_single_ic_has_none_stdev_and_ir(self):
        rows = [CompositeICRow(1, T0, 90, "SPY", 5, 0.10, 0.0, 0.0, 0.6)]
        summary = aggregate(rows)
        assert summary.mean_ic == pytest.approx(0.10)
        assert summary.ic_stdev is None  # need ≥2 for stdev
        assert summary.ic_ir is None  # depends on stdev


class TestUniverseHash:
    """ADR-021 PR-A: the per-rebalance universe_hash pins the scored name set so the
    Phase-2 gate can refuse a non-comparable (e.g. survivorship-biased) universe."""

    def test_order_invariant_and_dedup(self):
        assert universe_hash(["AAPL", "MSFT"]) == universe_hash(["MSFT", "AAPL"])
        # duplicates collapse (the cohort is a set of names).
        assert universe_hash(["AAPL", "AAPL", "MSFT"]) == universe_hash(["AAPL", "MSFT"])

    def test_different_universes_differ(self):
        assert universe_hash(["AAPL", "MSFT"]) != universe_hash(["AAPL", "XOM"])

    def test_row_universe_hash_reflects_cohort(self):
        runs = [_run(1, T0, {"AAPL": _score(0.8), "MSFT": _score(0.4), "XOM": _score(-0.6)})]
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, total_return=0.15),
                "MSFT": _path(T0, 91, total_return=0.05),
                "XOM": _path(T0, 91, total_return=-0.10),
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert rows[0].universe_hash == universe_hash(["AAPL", "MSFT", "XOM"])

    def test_empty_cohort_has_none_universe_hash(self):
        # SPY missing → no forward returns → empty cohort → no universe to hash.
        runs = [_run(1, T0, {"AAPL": _score(0.5), "MSFT": _score(0.3)})]
        store = _FakeStore({"AAPL": _path(T0, 91, 0.1), "MSFT": _path(T0, 91, 0.1)})
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert rows[0].n_tickers == 0
        assert rows[0].universe_hash is None

    def test_dropped_ticker_changes_hash(self):
        """A name without forward data drops from the cohort → the hash reflects only
        the names that actually entered the IC (the comparability invariant)."""
        runs = [_run(1, T0, {"AAPL": _score(0.8), "MSFT": _score(0.4), "XOM": _score(-0.6)})]
        # XOM has no price history → drops from the cohort.
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, total_return=0.15),
                "MSFT": _path(T0, 91, total_return=0.05),
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=90))
        assert rows[0].n_tickers == 2
        assert rows[0].universe_hash == universe_hash(["AAPL", "MSFT"])
        assert rows[0].universe_hash != universe_hash(["AAPL", "MSFT", "XOM"])


class TestHorizonAndBenchmark:
    def test_horizon_propagates_to_row(self):
        runs = [_run(1, T0, {"AAPL": _score(0.5), "MSFT": _score(0.3)})]
        store = _FakeStore(
            {
                "AAPL": _path(T0, 91, 0.10),
                "MSFT": _path(T0, 91, 0.05),
                "SPY": _flat(T0, 91, 400.0),
            }
        )
        rows = list(composite_rank_ic(runs, store, horizon_days=30, benchmark="SPY"))
        assert rows[0].horizon_days == 30
        assert rows[0].benchmark == "SPY"
