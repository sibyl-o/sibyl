"""Tests for post-earnings announcement drift calculator."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.earnings_drift import (
    EarningsDriftCalculator,
    EarningsDriftConfig,
    EarningsSurprise,
)

# ============================================================
# EarningsDriftConfig defaults
# ============================================================


class TestEarningsDriftConfig:
    def test_default_values(self) -> None:
        cfg = EarningsDriftConfig()
        assert cfg.drift_windows == (1, 5, 21, 63)
        assert cfg.sue_lookback == 8
        assert cfg.sue_threshold == pytest.approx(1.5)

    def test_custom_values(self) -> None:
        cfg = EarningsDriftConfig(drift_windows=(1, 10), sue_lookback=4, sue_threshold=2.0)
        assert cfg.drift_windows == (1, 10)
        assert cfg.sue_lookback == 4
        assert cfg.sue_threshold == pytest.approx(2.0)

    def test_frozen(self) -> None:
        cfg = EarningsDriftConfig()
        with pytest.raises(AttributeError):
            cfg.sue_lookback = 12  # type: ignore[misc]


# ============================================================
# compute_sue
# ============================================================


class TestComputeSUE:
    def test_basic_positive_surprise(self) -> None:
        calc = EarningsDriftCalculator()
        # actual > consensus with known std
        sue = calc.compute_sue(1.50, 1.00, [0.1, -0.2, 0.3, 0.0])
        assert sue > 0

    def test_basic_negative_surprise(self) -> None:
        calc = EarningsDriftCalculator()
        sue = calc.compute_sue(0.80, 1.00, [0.1, -0.2, 0.3, 0.0])
        assert sue < 0

    def test_exact_meet(self) -> None:
        calc = EarningsDriftCalculator()
        sue = calc.compute_sue(1.00, 1.00, [0.1, -0.2, 0.3])
        assert sue == pytest.approx(0.0)

    def test_standardization_magnitude(self) -> None:
        calc = EarningsDriftCalculator()
        # Surprise = 0.5, std of [0.5, 0.5, 0.5, 0.5] with ddof=1 = 0
        # → falls back to raw surprise
        sue_zero_std = calc.compute_sue(1.50, 1.00, [0.5, 0.5, 0.5, 0.5])
        assert sue_zero_std == pytest.approx(0.5)

        # With varying history, SUE = surprise / std
        hist = [0.1, -0.1, 0.2, -0.2]
        std = float(np.std(hist, ddof=1))
        sue = calc.compute_sue(1.50, 1.00, hist)
        assert sue == pytest.approx(0.5 / std)

    def test_empty_history_returns_raw(self) -> None:
        calc = EarningsDriftCalculator()
        sue = calc.compute_sue(2.00, 1.50, [])
        assert sue == pytest.approx(0.5)

    def test_single_history_returns_raw(self) -> None:
        calc = EarningsDriftCalculator()
        # Only 1 data point — can't compute std with ddof=1
        sue = calc.compute_sue(2.00, 1.50, [0.3])
        assert sue == pytest.approx(0.5)

    def test_lookback_truncation(self) -> None:
        cfg = EarningsDriftConfig(sue_lookback=3)
        calc = EarningsDriftCalculator(config=cfg)
        # 10 historical values, only last 3 used
        long_hist = [0.01] * 7 + [1.0, 2.0, 3.0]
        sue = calc.compute_sue(1.0, 0.0, long_hist)
        expected_std = float(np.std([1.0, 2.0, 3.0], ddof=1))
        assert sue == pytest.approx(1.0 / expected_std)

    def test_numpy_array_input(self) -> None:
        calc = EarningsDriftCalculator()
        hist = np.array([0.1, -0.2, 0.3, -0.1])
        sue = calc.compute_sue(1.5, 1.0, hist)
        expected_std = float(np.std(hist, ddof=1))
        assert sue == pytest.approx(0.5 / expected_std)


# ============================================================
# compute_car
# ============================================================


class TestComputeCAR:
    def test_basic_positive_drift(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        # Stock: +5%, Benchmark: +2% → CAR = +3%
        car = calc.compute_car([100.0, 105.0], [100.0, 102.0])
        assert "1d" in car
        assert car["1d"] == pytest.approx(0.03)

    def test_negative_drift(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        # Stock: -3%, Benchmark: +1% → CAR = -4%
        car = calc.compute_car([100.0, 97.0], [100.0, 101.0])
        assert car["1d"] == pytest.approx(-0.04)

    def test_multiple_windows(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1, 3)))
        prices = [100.0, 102.0, 103.0, 106.0]
        bench = [100.0, 101.0, 101.0, 102.0]
        car = calc.compute_car(prices, bench)
        assert "1d" in car
        assert "3d" in car
        assert car["1d"] == pytest.approx(0.02 - 0.01)
        assert car["3d"] == pytest.approx(0.06 - 0.02)

    def test_window_exceeds_data(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1, 5, 21)))
        # Only 3 data points — windows 5 and 21 should be omitted
        car = calc.compute_car([100.0, 102.0, 103.0], [100.0, 101.0, 101.5])
        assert "1d" in car
        assert "5d" not in car
        assert "21d" not in car

    def test_empty_prices(self) -> None:
        calc = EarningsDriftCalculator()
        car = calc.compute_car([], [])
        assert car == {}

    def test_single_price_point(self) -> None:
        calc = EarningsDriftCalculator()
        car = calc.compute_car([100.0], [100.0])
        assert car == {}

    def test_zero_base_price(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        car = calc.compute_car([0.0, 105.0], [100.0, 102.0])
        assert car == {}

    def test_zero_benchmark_base(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        car = calc.compute_car([100.0, 105.0], [0.0, 102.0])
        assert car == {}

    def test_numpy_array_input(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        car = calc.compute_car(np.array([100.0, 110.0]), np.array([100.0, 103.0]))
        assert car["1d"] == pytest.approx(0.07)


# ============================================================
# score_drift
# ============================================================


class TestScoreDrift:
    def test_positive_sue_positive_car(self) -> None:
        calc = EarningsDriftCalculator()
        score = calc.score_drift(2.0, {"1d": 0.03, "5d": 0.05})
        assert score == pytest.approx(0.04)  # mean(0.03, 0.05) = 0.04, sign(2) = +1

    def test_negative_sue_negative_car(self) -> None:
        calc = EarningsDriftCalculator()
        # Negative SUE with negative drift → positive signal (both bearish)
        score = calc.score_drift(-1.5, {"1d": -0.02, "5d": -0.04})
        mean_car = (-0.02 + -0.04) / 2
        assert score == pytest.approx(-1.0 * mean_car)

    def test_negative_sue_positive_car_reversal(self) -> None:
        calc = EarningsDriftCalculator()
        # Miss + positive drift → negative signal (anomalous reversal)
        score = calc.score_drift(-2.0, {"1d": 0.03})
        assert score == pytest.approx(-0.03)

    def test_empty_car(self) -> None:
        calc = EarningsDriftCalculator()
        score = calc.score_drift(3.0, {})
        assert score == pytest.approx(0.0)

    def test_zero_sue(self) -> None:
        calc = EarningsDriftCalculator()
        score = calc.score_drift(0.0, {"1d": 0.05})
        assert score == pytest.approx(0.0)  # sign(0) = 0


# ============================================================
# batch_score
# ============================================================


class TestBatchScore:
    def test_single_event(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        events = [
            {
                "ticker": "AAPL",
                "report_date": "2026-01-30",
                "actual_eps": 2.10,
                "consensus_eps": 2.00,
                "historical_surprises": [0.05, -0.10, 0.08],
                "prices_post": [150.0, 155.0],
                "benchmark_post": [100.0, 101.0],
            }
        ]
        results = calc.batch_score(events)
        assert len(results) == 1
        r = results[0]
        assert isinstance(r, EarningsSurprise)
        assert r.ticker == "AAPL"
        assert r.report_date == "2026-01-30"
        assert r.actual_eps == pytest.approx(2.10)
        assert r.consensus_eps == pytest.approx(2.00)
        assert r.sue_score > 0
        assert "1d" in r.car

    def test_multiple_events(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        events = [
            {
                "ticker": "AAPL",
                "report_date": "2026-01-30",
                "actual_eps": 2.10,
                "consensus_eps": 2.00,
                "historical_surprises": [0.05, -0.10, 0.08],
                "prices_post": [150.0, 155.0],
                "benchmark_post": [100.0, 101.0],
            },
            {
                "ticker": "MSFT",
                "report_date": "2026-01-30",
                "actual_eps": 3.00,
                "consensus_eps": 3.20,
                "historical_surprises": [0.1, 0.2, -0.05],
                "prices_post": [400.0, 392.0],
                "benchmark_post": [100.0, 101.0],
            },
        ]
        results = calc.batch_score(events)
        assert len(results) == 2
        assert results[0].ticker == "AAPL"
        assert results[0].sue_score > 0  # beat
        assert results[1].ticker == "MSFT"
        assert results[1].sue_score < 0  # miss

    def test_missing_prices_yields_empty_car(self) -> None:
        calc = EarningsDriftCalculator()
        events = [
            {
                "ticker": "TSLA",
                "report_date": "2026-02-01",
                "actual_eps": 1.0,
                "consensus_eps": 0.8,
                "historical_surprises": [0.1, -0.1, 0.2],
            }
        ]
        results = calc.batch_score(events)
        assert len(results) == 1
        assert results[0].car == {}

    def test_fallback_price_data(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        events = [
            {
                "ticker": "GOOG",
                "report_date": "2026-02-15",
                "actual_eps": 1.80,
                "consensus_eps": 1.70,
                "historical_surprises": [0.05, 0.1],
            }
        ]
        price_data = {"GOOG": [170.0, 175.0]}
        benchmark = [100.0, 101.0]
        results = calc.batch_score(events, price_data=price_data, benchmark=benchmark)
        assert len(results) == 1
        assert "1d" in results[0].car

    def test_per_event_prices_override_fallback(self) -> None:
        calc = EarningsDriftCalculator(config=EarningsDriftConfig(drift_windows=(1,)))
        events = [
            {
                "ticker": "AMZN",
                "report_date": "2026-03-01",
                "actual_eps": 1.00,
                "consensus_eps": 0.90,
                "historical_surprises": [0.05, 0.1],
                "prices_post": [200.0, 210.0],  # +5%
                "benchmark_post": [100.0, 101.0],  # +1%
            }
        ]
        # Fallback prices would give different CAR — verify event overrides
        price_data = {"AMZN": [200.0, 200.0]}  # 0% return
        benchmark = [100.0, 100.0]  # 0% return
        results = calc.batch_score(events, price_data=price_data, benchmark=benchmark)
        assert results[0].car["1d"] == pytest.approx(0.04)  # 5% - 1% from per-event

    def test_empty_events(self) -> None:
        calc = EarningsDriftCalculator()
        results = calc.batch_score([])
        assert results == []

    def test_defaults_for_missing_fields(self) -> None:
        calc = EarningsDriftCalculator()
        events = [{}]  # All fields missing
        results = calc.batch_score(events)
        assert len(results) == 1
        assert results[0].ticker == "UNKNOWN"
        assert results[0].report_date == ""
        assert results[0].actual_eps == pytest.approx(0.0)
        assert results[0].consensus_eps == pytest.approx(0.0)
        assert results[0].sue_score == pytest.approx(0.0)
        assert results[0].car == {}
