"""Unit tests for FestinaSourcePerformanceTracker + autofit_weights."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.trading.festina_autofit import (
    FestinaSourcePerformanceTracker,
    SourceObservation,
    SourceStats,
    _average_ranks,
    _rank_correlation,
    autofit_weights,
)

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _obs(
    source: str,
    ticker: str,
    magnitude: float,
    target: float,
    day_offset: int = 0,
) -> SourceObservation:
    return SourceObservation(
        source=source,
        ticker=ticker,
        observed_at=NOW - timedelta(days=day_offset),
        magnitude=magnitude,
        realized_target=target,
    )


class TestRankCorrelation:
    def test_perfect_agreement(self):
        ic = _rank_correlation([1.0, 2.0, 3.0], [10.0, 20.0, 30.0])
        assert ic == pytest.approx(1.0)

    def test_perfect_anti_agreement(self):
        ic = _rank_correlation([1.0, 2.0, 3.0], [30.0, 20.0, 10.0])
        assert ic == pytest.approx(-1.0)

    def test_zero_correlation(self):
        # X and Y are constructed to be orthogonal in ranks.
        ic = _rank_correlation([1.0, 2.0, 3.0, 4.0], [2.0, 4.0, 1.0, 3.0])
        assert abs(ic) < 0.5

    def test_singleton_returns_none(self):
        assert _rank_correlation([1.0], [1.0]) is None

    def test_constant_input_returns_none(self):
        assert _rank_correlation([1.0, 1.0, 1.0], [2.0, 3.0, 4.0]) is None

    def test_length_mismatch_raises(self):
        with pytest.raises(ValueError, match="length mismatch"):
            _rank_correlation([1.0, 2.0], [1.0])

    def test_tied_ranks_use_mean(self):
        # Ranks for [3, 1, 3] should be [2.5, 1, 2.5] — the tie at value 3
        # gets averaged rank (2+3)/2 = 2.5.
        ranks = _average_ranks([3.0, 1.0, 3.0])
        assert ranks == [2.5, 1.0, 2.5]


class TestNumericalStability:
    def test_near_constant_ic_does_not_explode_ir(self):
        # Regression: with many periods producing exactly the same per-period
        # IC, floating-point noise in pstdev (~1e-16) used to produce IR ~1e16.
        # The epsilon threshold keeps IR bounded at the fallback value (1.0).
        t = FestinaSourcePerformanceTracker()
        for day in range(30):
            # Three-ticker perfect-aligned period, replicated 30x.
            t.add(_obs("s", "A", 1.0, 0.10, day_offset=day))
            t.add(_obs("s", "B", 0.0, 0.0, day_offset=day))
            t.add(_obs("s", "C", -1.0, -0.10, day_offset=day))
        stats = t.stats()
        assert stats["s"].ic_ir == pytest.approx(1.0)
        assert stats["s"].n_periods == 30


class TestTrackerBasics:
    def test_empty_stats_returns_empty_dict(self):
        t = FestinaSourcePerformanceTracker()
        assert t.stats() == {}

    def test_n_observations_counts_correctly(self):
        t = FestinaSourcePerformanceTracker()
        t.add(_obs("a", "AAPL", 0.5, 0.02))
        t.add(_obs("a", "MSFT", 0.3, 0.01))
        t.add(_obs("b", "AAPL", -0.5, 0.02))
        assert t.n_observations("a") == 2
        assert t.n_observations("b") == 1
        assert t.n_observations("missing") == 0

    def test_single_observation_period_contributes_nothing(self):
        # A single-ticker period has no cross-sectional IC.
        t = FestinaSourcePerformanceTracker()
        t.add(_obs("a", "AAPL", 0.5, 0.02))
        stats = t.stats()
        assert stats == {}

    def test_add_many(self):
        t = FestinaSourcePerformanceTracker()
        t.add_many(
            [_obs("a", "AAPL", 0.5, 0.02), _obs("a", "MSFT", 0.3, 0.01)],
        )
        assert t.n_observations("a") == 2


class TestTrackerIC:
    def test_perfect_source_gets_ic_one(self):
        t = FestinaSourcePerformanceTracker()
        # Single period with 3 tickers, magnitudes rank identically to targets.
        t.add_many(
            [
                _obs("perfect", "A", 1.0, 10.0),
                _obs("perfect", "B", 0.5, 5.0),
                _obs("perfect", "C", -1.0, -5.0),
            ]
        )
        stats = t.stats()
        assert stats["perfect"].mean_ic == pytest.approx(1.0)

    def test_negative_source_clipped_to_zero_ir(self):
        t = FestinaSourcePerformanceTracker()
        # Consistently anti-aligned: magnitudes rank opposite to targets.
        for day in range(3):
            t.add_many(
                [
                    _obs("bad", "A", 1.0, -1.0, day_offset=day * 7),
                    _obs("bad", "B", -1.0, 1.0, day_offset=day * 7),
                ]
            )
        stats = t.stats()
        assert stats["bad"].mean_ic < 0
        assert stats["bad"].ic_ir == 0.0  # clipped

    def test_multiple_sources_tracked_independently(self):
        t = FestinaSourcePerformanceTracker()
        t.add_many(
            [
                _obs("good", "A", 1.0, 10.0),
                _obs("good", "B", -1.0, -10.0),
                _obs("bad", "A", 1.0, -10.0),
                _obs("bad", "B", -1.0, 10.0),
            ]
        )
        stats = t.stats()
        assert set(stats) == {"good", "bad"}
        assert stats["good"].mean_ic > 0
        assert stats["bad"].mean_ic < 0

    def test_source_filter_returns_subset(self):
        t = FestinaSourcePerformanceTracker()
        t.add_many(
            [
                _obs("a", "A", 1.0, 10.0),
                _obs("a", "B", -1.0, -10.0),
                _obs("b", "A", 1.0, -10.0),
                _obs("b", "B", -1.0, 10.0),
            ]
        )
        stats = t.stats(source="a")
        assert set(stats) == {"a"}


class TestAutofitWeights:
    def test_no_stats_returns_normalized_prior(self):
        prior = {"a": 0.4, "b": 0.3, "c": 0.3}
        out = autofit_weights(stats={}, prior=prior)
        assert sum(out.values()) == pytest.approx(1.0)
        # With no measurements, output equals prior (already normalized).
        for k in prior:
            assert out[k] == pytest.approx(prior[k])

    def test_full_data_replaces_prior(self):
        # With enough periods, measured IR dominates.
        prior = {"a": 0.5, "b": 0.5}
        stats = {
            "a": SourceStats(
                "a", n_observations=100, mean_ic=0.3, std_ic=0.1, ic_ir=3.0, n_periods=52
            ),
            "b": SourceStats(
                "b", n_observations=100, mean_ic=0.1, std_ic=0.1, ic_ir=1.0, n_periods=52
            ),
        }
        out = autofit_weights(stats=stats, prior=prior, min_periods=52)
        # IR ratio 3:1 → weights 0.75 / 0.25.
        assert out["a"] == pytest.approx(0.75)
        assert out["b"] == pytest.approx(0.25)

    def test_thin_data_shrinks_toward_prior(self):
        # With 0 periods, output should skew toward prior even if measured
        # IR is strong.
        prior = {"a": 0.8, "b": 0.2}
        stats = {
            "a": SourceStats(
                "a", n_observations=0, mean_ic=0.0, std_ic=0.0, ic_ir=0.0, n_periods=0
            ),
            "b": SourceStats(
                "b", n_observations=0, mean_ic=0.0, std_ic=0.0, ic_ir=0.0, n_periods=0
            ),
        }
        out = autofit_weights(stats=stats, prior=prior)
        # Without measured signal, output defaults to prior.
        assert out["a"] > out["b"]

    def test_negative_ir_clipped_to_zero_weight(self):
        # A source with negative IR should get weight 0 after normalization
        # (not a negative/contrarian weight).
        prior = {"a": 0.5, "b": 0.5}
        stats = {
            "a": SourceStats(
                "a", n_observations=100, mean_ic=0.3, std_ic=0.1, ic_ir=3.0, n_periods=52
            ),
            "b": SourceStats(
                "b", n_observations=100, mean_ic=-0.2, std_ic=0.1, ic_ir=0.0, n_periods=52
            ),
        }
        out = autofit_weights(stats=stats, prior=prior, min_periods=52)
        assert out["a"] == pytest.approx(1.0)
        assert out["b"] == pytest.approx(0.0)

    def test_all_negative_falls_back_to_prior(self, caplog):
        import logging

        prior = {"a": 0.6, "b": 0.4}
        stats = {
            "a": SourceStats(
                "a", n_observations=50, mean_ic=-0.2, std_ic=0.1, ic_ir=0.0, n_periods=52
            ),
            "b": SourceStats(
                "b", n_observations=50, mean_ic=-0.1, std_ic=0.1, ic_ir=0.0, n_periods=52
            ),
        }
        with caplog.at_level(logging.WARNING):
            out = autofit_weights(stats=stats, prior=prior, min_periods=52)
        assert out == {"a": pytest.approx(0.6), "b": pytest.approx(0.4)}
        assert any("all-zero posterior" in rec.message for rec in caplog.records)

    def test_sources_missing_from_stats_use_prior(self):
        # A source in prior but absent from stats should keep its prior weight.
        prior = {"a": 0.6, "b": 0.4}
        stats = {
            "a": SourceStats(
                "a", n_observations=100, mean_ic=0.3, std_ic=0.1, ic_ir=3.0, n_periods=52
            ),
        }
        out = autofit_weights(stats=stats, prior=prior, min_periods=52)
        # b keeps its prior weight (0.4) while a gets measured (3.0); normalized.
        total_unnorm = 3.0 + 0.4
        assert out["a"] == pytest.approx(3.0 / total_unnorm)
        assert out["b"] == pytest.approx(0.4 / total_unnorm)

    def test_rejects_empty_prior(self):
        with pytest.raises(ValueError, match="prior must not be empty"):
            autofit_weights(stats={}, prior={})

    def test_rejects_invalid_min_periods(self):
        with pytest.raises(ValueError, match="min_periods"):
            autofit_weights(stats={}, prior={"a": 1.0}, min_periods=0)

    def test_rejects_shrinkage_out_of_range(self):
        with pytest.raises(ValueError, match="shrinkage"):
            autofit_weights(stats={}, prior={"a": 1.0}, shrinkage=1.5)

    def test_output_sums_to_one(self):
        # Spot-check normalization on a varied input.
        prior = {"a": 0.2, "b": 0.3, "c": 0.5}
        stats = {
            "a": SourceStats(
                "a", n_observations=100, mean_ic=0.2, std_ic=0.1, ic_ir=2.0, n_periods=52
            ),
            "c": SourceStats(
                "c", n_observations=100, mean_ic=0.1, std_ic=0.1, ic_ir=1.0, n_periods=52
            ),
        }
        out = autofit_weights(stats=stats, prior=prior, min_periods=52)
        assert sum(out.values()) == pytest.approx(1.0)
