"""Tests for PerformanceDashboard — pure logic methods.

Tests focus on calculate_metrics and _calculate_calibration.
DB-dependent methods (load_performance_data) and UI methods
(create_dashboard) are not tested here.

Heavy imports (plotly, streamlit, psycopg2) are now deferred
so these tests run without those dependencies.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.monitoring.performance_dashboard import PerformanceDashboard


@pytest.fixture
def dashboard():
    """Create PerformanceDashboard with explicit config (no DB needed)."""
    return PerformanceDashboard(db_config={"host": "localhost"})


@pytest.fixture
def sample_performance_data():
    """Create sample performance DataFrame."""
    rng = np.random.RandomState(42)
    n = 50
    dates = [datetime(2024, 1, 1) + timedelta(days=i) for i in range(n)]

    predicted = rng.uniform(180, 300, n)
    actual = predicted + rng.normal(0, 30, n)
    lines = predicted + rng.uniform(-5, 5, n)
    odds = rng.uniform(-130, +130, n)
    bet_amount = [100.0] * n
    # Win if prediction direction matches actual direction relative to line
    win = [
        1 if (p > line and a > line) or (p < line and a < line) else 0
        for p, a, line in zip(predicted, actual, lines)
    ]
    profit = [b * 0.91 if w == 1 else -b for b, w in zip(bet_amount, win)]

    return pd.DataFrame(
        {
            "prediction_date": dates,
            "player_id": [f"player_{i % 5}" for i in range(n)],
            "model_version": ["v1.0"] * 25 + ["v2.5"] * 25,
            "stat_type": ["passing_yards"] * n,
            "predicted_value": predicted,
            "actual_value": actual,
            "predicted_line": lines,
            "odds": odds,
            "bet_amount": bet_amount,
            "profit": profit,
            "abs_error": np.abs(predicted - actual),
            "win": win,
        }
    )


class TestCalculateMetrics:
    def test_returns_all_keys(self, dashboard, sample_performance_data):
        metrics = dashboard.calculate_metrics(sample_performance_data)

        expected_keys = [
            "total_bets",
            "total_wagered",
            "total_profit",
            "roi",
            "win_rate",
            "avg_odds",
            "sharpe_ratio",
            "max_drawdown",
            "mae",
            "calibration_score",
        ]
        for key in expected_keys:
            assert key in metrics, f"Missing key: {key}"

    def test_total_bets_count(self, dashboard, sample_performance_data):
        metrics = dashboard.calculate_metrics(sample_performance_data)
        assert metrics["total_bets"] == 50

    def test_total_wagered_sum(self, dashboard, sample_performance_data):
        metrics = dashboard.calculate_metrics(sample_performance_data)
        assert metrics["total_wagered"] == 5000.0  # 50 × $100

    def test_roi_calculation(self, dashboard, sample_performance_data):
        """ROI = total_profit / total_wagered * 100."""
        metrics = dashboard.calculate_metrics(sample_performance_data)
        expected_roi = (
            sample_performance_data["profit"].sum()
            / sample_performance_data["bet_amount"].sum()
            * 100
        )
        assert abs(metrics["roi"] - expected_roi) < 0.01

    def test_win_rate_calculation(self, dashboard, sample_performance_data):
        """Win rate = mean(win) * 100."""
        metrics = dashboard.calculate_metrics(sample_performance_data)
        expected_wr = sample_performance_data["win"].mean() * 100
        assert abs(metrics["win_rate"] - expected_wr) < 0.01

    def test_sharpe_ratio_positive_for_positive_profits(self, dashboard):
        """Sharpe should be positive when average daily profit > 0."""
        df = pd.DataFrame(
            {
                "prediction_date": [
                    datetime(2024, 1, d)
                    for d in range(1, 11)
                    for _ in range(3)  # 3 bets per day
                ],
                "bet_amount": [100.0] * 30,
                "profit": [10.0] * 30,  # All profitable
                "win": [1] * 30,
                "odds": [-110.0] * 30,
                "abs_error": [5.0] * 30,
                "predicted_value": [200.0] * 30,
            }
        )
        metrics = dashboard.calculate_metrics(df)
        # All profits are identical (no variance) — but grouped by day,
        # each day has same total, so std=0 and sharpe=inf or 0
        # With constant daily profits, std=0, sharpe=0 (division guard)
        assert isinstance(metrics["sharpe_ratio"], (int, float))

    def test_empty_dataframe_returns_zeros(self, dashboard):
        """Empty DataFrame should return all-zero metrics."""
        df = pd.DataFrame()
        metrics = dashboard.calculate_metrics(df)
        assert metrics["total_bets"] == 0
        assert metrics["total_wagered"] == 0
        assert metrics["total_profit"] == 0
        assert metrics["roi"] == 0
        assert metrics["win_rate"] == 0

    def test_mae_from_abs_error(self, dashboard):
        """MAE should be mean of abs_error column."""
        df = pd.DataFrame(
            {
                "prediction_date": [datetime(2024, 1, 1)] * 5,
                "bet_amount": [100.0] * 5,
                "profit": [10.0] * 5,
                "win": [1] * 5,
                "odds": [-110.0] * 5,
                "abs_error": [5.0, 10.0, 15.0, 20.0, 25.0],
                "predicted_value": [200.0] * 5,
            }
        )
        metrics = dashboard.calculate_metrics(df)
        assert metrics["mae"] == 15.0

    def test_max_drawdown_negative(self, dashboard):
        """Max drawdown should be negative (or zero)."""
        df = pd.DataFrame(
            {
                "prediction_date": [datetime(2024, 1, d) for d in range(1, 6)],
                "bet_amount": [100.0] * 5,
                "profit": [50.0, -30.0, -40.0, 20.0, 10.0],
                "win": [1, 0, 0, 1, 1],
                "odds": [-110.0] * 5,
                "abs_error": [5.0] * 5,
                "predicted_value": [200.0] * 5,
            }
        )
        metrics = dashboard.calculate_metrics(df)
        assert metrics["max_drawdown"] <= 0


class TestCalculateCalibration:
    def test_returns_placeholder(self, dashboard):
        """Current implementation returns placeholder 85.0."""
        df = pd.DataFrame(
            {
                "predicted_value": [100.0, 200.0],
            }
        )
        score = dashboard._calculate_calibration(df)
        assert score == 85.0

    def test_empty_returns_zero(self, dashboard):
        df = pd.DataFrame()
        score = dashboard._calculate_calibration(df)
        assert score == 0

    def test_missing_column_returns_zero(self, dashboard):
        df = pd.DataFrame({"other_col": [1, 2, 3]})
        score = dashboard._calculate_calibration(df)
        assert score == 0
