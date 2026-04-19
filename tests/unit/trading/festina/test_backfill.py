"""Unit tests for the Festina autofit backfill generator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.trading.festina import DEFAULT_WEIGHTS
from sibyl.trading.festina.autofit import (
    FestinaSourcePerformanceTracker,
    SourceObservation,
)
from sibyl.trading.festina.backfill import BackfillStats, iter_observations

# Post-close ET timestamp so `_to_utc_midnight` (which now anchors to
# the most recent completed market close) keeps the same trading day.
# 21:30 UTC on 2026-01-15 = 16:30 ET on the same Thursday → anchor =
# 2026-01-15 UTC midnight, matching the synthetic price-bar dates.
T0 = datetime(2026, 1, 15, 21, 30, 0, tzinfo=UTC)


class _FakeStore:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self._frames = frames

    def load_prices(self, ticker: str):
        return self._frames.get(ticker)


def _flat_price(start: datetime, n: int, close: float) -> pd.DataFrame:
    dates = [start + timedelta(days=i) for i in range(n)]
    return pd.DataFrame({"date": dates, "close": [close] * n})


def _rising_price(start: datetime, n: int, slope_pct: float) -> pd.DataFrame:
    """close_i = 100 * (1 + slope_pct/100)**i — smooth compounding."""
    dates = [start + timedelta(days=i) for i in range(n)]
    closes = [100.0 * (1.0 + slope_pct / 100.0) ** i for i in range(n)]
    return pd.DataFrame({"date": dates, "close": closes})


def _run_row(
    run_id: int,
    run_at: datetime,
    tickers: dict[str, dict],
) -> dict:
    """Shape matches FestinaRunRepository.get_latest() output."""
    return {
        "run_id": run_id,
        "run_at": run_at,
        "scores": tickers,
        "config_hash": "abc",
    }


def _score(
    composite: float,
    by_source: dict[str, float],
    raw_magnitudes: dict[str, float] | None = None,
) -> dict:
    """Score-dict shape for festina_runs.scores JSONB."""
    d = {"composite": composite, "by_source": dict(by_source)}
    if raw_magnitudes is not None:
        d["raw_magnitudes"] = dict(raw_magnitudes)
    return d


class TestRawMode:
    def test_emits_one_observation_per_source_per_ticker(self):
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(
                        composite=0.5,
                        by_source={"equities_v7": 0.3, "accumulation": 0.2},
                        raw_magnitudes={"equities_v7": 0.8, "accumulation": 0.6},
                    )
                },
            )
        ]
        store = _FakeStore(
            {
                "AAPL": _rising_price(T0, 200, slope_pct=0.1),
                "SPY": _flat_price(T0, 200, 400.0),
            }
        )
        obs = list(iter_observations(runs, store, horizon_days=90, mode="raw"))
        # Two sources × one ticker × one run = 2 observations
        assert len(obs) == 2
        mags = {o.source: o.magnitude for o in obs}
        assert mags == {"equities_v7": 0.8, "accumulation": 0.6}

    def test_skips_rows_without_raw_magnitudes(self):
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(
                        composite=0.5,
                        by_source={"equities_v7": 0.3},
                        # no raw_magnitudes
                    )
                },
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        stats = BackfillStats()
        obs = list(iter_observations(runs, store, mode="raw", stats=stats))
        assert obs == []
        assert stats.skipped_wrong_mode >= 1

    def test_raw_mode_mixed_sources_emits_only_raw_sources(self):
        # One run where source A has raw_magnitudes but source B does not
        # (covered only by by_source). --mode raw should emit A and skip B.
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(
                        composite=0.5,
                        by_source={"equities_v7": 0.3, "accumulation": 0.2},
                        raw_magnitudes={"equities_v7": 0.8},  # no accumulation
                    )
                },
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        stats = BackfillStats()
        obs = list(iter_observations(runs, store, mode="raw", stats=stats))
        assert len(obs) == 1
        assert obs[0].source == "equities_v7"
        assert obs[0].magnitude == pytest.approx(0.8)
        assert stats.skipped_wrong_mode == 1  # accumulation was skipped


class TestProxyMode:
    def test_proxy_inverts_weighting(self):
        # If by_source = 0.3 for equities_v7 (weight 0.20 default), the
        # proxy raw magnitude = 0.3 / (0.20 / sum_weights). With 7 default
        # sources totaling 1.0, normalized_weight[equities_v7] = 0.20, so
        # proxy = 0.3 / 0.20 = 1.5.
        runs = [
            _run_row(
                1,
                T0,
                {"AAPL": _score(composite=0.3, by_source={"equities_v7": 0.3})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="proxy"))
        assert len(obs) == 1
        # DEFAULT_WEIGHTS sums to 1.0, so proxy = by_source / weight.
        expected = 0.3 / DEFAULT_WEIGHTS["equities_v7"]
        assert obs[0].magnitude == pytest.approx(expected)

    def test_proxy_emits_zero_for_zero_contribution(self):
        # by_source=0.0 is a defined contribution (source fired, produced
        # nothing) — rank correlation still wants to see it in the cohort
        # alongside non-zero sources. Should emit magnitude 0, not skip.
        runs = [
            _run_row(
                1,
                T0,
                {"AAPL": _score(composite=0.0, by_source={"equities_v7": 0.0})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        stats = BackfillStats()
        obs = list(iter_observations(runs, store, mode="proxy", stats=stats))
        assert len(obs) == 1
        assert obs[0].magnitude == pytest.approx(0.0)
        assert stats.skipped_no_raw_magnitudes == 0


class TestAutoMode:
    def test_prefers_raw_when_available(self):
        # Row has both raw and weighted. Auto uses raw; value is 0.8.
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(
                        composite=0.3,
                        by_source={"equities_v7": 0.3},
                        raw_magnitudes={"equities_v7": 0.8},
                    )
                },
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="auto"))
        assert obs[0].magnitude == pytest.approx(0.8)

    def test_falls_back_to_proxy_for_old_runs(self):
        runs = [
            _run_row(
                1,
                T0,
                {"AAPL": _score(composite=0.3, by_source={"equities_v7": 0.3})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="auto"))
        assert len(obs) == 1
        expected = 0.3 / DEFAULT_WEIGHTS["equities_v7"]
        assert obs[0].magnitude == pytest.approx(expected)


class TestForwardReturnJoin:
    def test_computes_excess_return_per_ticker(self):
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(
                        composite=0.5,
                        by_source={"equities_v7": 0.5},
                        raw_magnitudes={"equities_v7": 0.8},
                    )
                },
            )
        ]
        # AAPL rises exactly 10% from T to T+90, SPY flat → excess = +10%.
        # Need n=91 so step 90 is the last bar (indexed 0..90 inclusive).
        aapl = _daily_return_path(T0, 91, total_return=0.10)
        spy = _flat_price(T0, 91, 400.0)
        store = _FakeStore({"AAPL": aapl, "SPY": spy})
        obs = list(iter_observations(runs, store, horizon_days=90, mode="raw"))
        assert len(obs) == 1
        assert obs[0].realized_target == pytest.approx(0.10, abs=1e-6)

    def test_skips_tickers_without_forward_data(self):
        # Ticker history ends before T+90.
        runs = [
            _run_row(
                1,
                T0,
                {"AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8})},
            )
        ]
        store = _FakeStore({"AAPL": _flat_price(T0, 30, 100.0), "SPY": _flat_price(T0, 200, 400.0)})
        stats = BackfillStats()
        obs = list(iter_observations(runs, store, horizon_days=90, stats=stats))
        assert obs == []
        assert stats.skipped_no_forward_return >= 1


class TestTradingDaySnap:
    def test_intraday_run_at_anchors_to_prior_close(self):
        # run_at at 14:35 UTC = 09:35 ET on 2026-01-15 (Thursday).
        # Pre-market-close (16:00 ET) → anchor rolls back to the prior
        # trading day = Wed 2026-01-14 → UTC midnight key.
        runs = [
            _run_row(
                1,
                datetime(2026, 1, 15, 14, 35, 22, tzinfo=UTC),
                {"AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="raw"))
        assert len(obs) == 1
        # P5 anchor: pre-close intraday observation → previous trading day.
        assert obs[0].observed_at == datetime(2026, 1, 14, 0, 0, 0, tzinfo=UTC)

    def test_post_close_run_at_keeps_same_day(self):
        # run_at at 22:00 UTC = 17:00 ET on 2026-01-15 → after market
        # close → anchor stays on the same trading day.
        runs = [
            _run_row(
                1,
                datetime(2026, 1, 15, 22, 0, 0, tzinfo=UTC),
                {"AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="raw"))
        assert obs[0].observed_at == datetime(2026, 1, 15, 0, 0, 0, tzinfo=UTC)

    def test_monday_intraday_anchors_to_friday(self):
        # Mon 09:00 ET pre-market → previous trading day = Friday.
        # 2026-01-19 (Mon) 14:00 UTC = 09:00 ET → anchor = Fri 2026-01-16.
        runs = [
            _run_row(
                1,
                datetime(2026, 1, 19, 14, 0, 0, tzinfo=UTC),
                {"AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="raw"))
        # Without the weekend rollback, would have been Sun 2026-01-18 — wrong.
        assert obs[0].observed_at == datetime(2026, 1, 16, 0, 0, 0, tzinfo=UTC)

    def test_string_run_at_parsed(self):
        runs = [
            _run_row(
                1,
                T0.isoformat(),
                {"AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="raw"))
        assert len(obs) == 1
        assert obs[0].observed_at.tzinfo is not None


class TestStatsTracking:
    def test_counters_reflect_processing(self):
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8}),
                    "BAD": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8}),
                },
            ),
            _run_row(
                2,
                T0 + timedelta(days=7),
                {"AAPL": _score(0.6, {"equities_v7": 0.6}, {"equities_v7": 0.9})},
            ),
        ]
        # AAPL has full data; BAD has no data
        store = _FakeStore(
            {
                "AAPL": _rising_price(T0, 200, 0.1),
                "SPY": _flat_price(T0, 200, 400.0),
                # BAD: no prices at all
            }
        )
        stats = BackfillStats()
        obs = list(iter_observations(runs, store, mode="raw", stats=stats))
        assert stats.runs_read == 2
        assert stats.observations_emitted == len(obs)
        # Only run 1 has BAD (ticker with no price data); run 2 has only AAPL.
        # So exactly 1 skip for missing forward-return data.
        assert stats.skipped_no_forward_return == 1


class TestEndToEndWithTracker:
    def test_emitted_observations_feed_tracker(self):
        # Full round-trip: backfill → tracker.add_many → stats() → valid IR.
        runs = [
            _run_row(
                1,
                T0,
                {
                    "AAPL": _score(0.8, {"equities_v7": 0.8}, {"equities_v7": 1.0}),
                    "XOM": _score(-0.8, {"equities_v7": -0.8}, {"equities_v7": -1.0}),
                },
            ),
            _run_row(
                2,
                T0 + timedelta(days=7),
                {
                    "AAPL": _score(0.7, {"equities_v7": 0.7}, {"equities_v7": 0.9}),
                    "XOM": _score(-0.7, {"equities_v7": -0.7}, {"equities_v7": -0.9}),
                },
            ),
        ]
        # AAPL rises, XOM falls — matching the signs of our signal.
        store = _FakeStore(
            {
                "AAPL": _daily_return_path(T0, 200, total_return=0.15),
                "XOM": _daily_return_path(T0, 200, total_return=-0.15),
                "SPY": _flat_price(T0, 200, 400.0),
            }
        )
        tracker = FestinaSourcePerformanceTracker()
        tracker.add_many(iter_observations(runs, store, mode="raw"))
        stats = tracker.stats()
        assert "equities_v7" in stats
        # Signal aligned with realized returns → positive IC.
        assert stats["equities_v7"].mean_ic > 0


def _daily_return_path(start: datetime, n: int, total_return: float) -> pd.DataFrame:
    """Smoothly compound to `total_return` over n-1 steps starting at 100."""
    import math

    if n <= 1:
        return pd.DataFrame({"date": [start], "close": [100.0]})
    daily = math.pow(1.0 + total_return, 1.0 / (n - 1)) - 1.0
    dates = [start + timedelta(days=i) for i in range(n)]
    closes = [100.0 * (1.0 + daily) ** i for i in range(n)]
    return pd.DataFrame({"date": dates, "close": closes})


class TestObservationShape:
    def test_emits_sourceobservation_instances(self):
        runs = [
            _run_row(
                1,
                T0,
                {"AAPL": _score(0.5, {"equities_v7": 0.5}, {"equities_v7": 0.8})},
            )
        ]
        store = _FakeStore(
            {"AAPL": _rising_price(T0, 200, 0.1), "SPY": _flat_price(T0, 200, 400.0)}
        )
        obs = list(iter_observations(runs, store, mode="raw"))
        assert all(isinstance(o, SourceObservation) for o in obs)
        assert obs[0].source == "equities_v7"
        assert obs[0].ticker == "AAPL"
        assert obs[0].observed_at.tzinfo == UTC
