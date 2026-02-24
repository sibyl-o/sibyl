"""Tests for AlphaDecayAnalyzer -- signal edge half-life tracking."""

import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from sibyl.monitoring.alpha_decay import (
    _MIN_OBS_FOR_FIT,
    AlphaDecayAnalyzer,
    AlphaDecayReport,
    _fit_half_life,
)


@pytest.fixture
def log_dir(tmp_path):
    """Sample JSONL with signal -> fill -> settlement lifecycle."""
    log = tmp_path / "trades.jsonl"
    events = [
        {
            "timestamp": "2026-02-23T10:00:00Z",
            "event": "signal",
            "data": {
                "contract_id": "KXBTC-TEST",
                "side": "yes",
                "price_cents": 50,
                "edge_cents": 8,
                "model_prob": 0.58,
                "risk_approved": True,
                "trace_id": "trace001",
            },
        },
        {
            "timestamp": "2026-02-23T10:00:05Z",
            "event": "fill",
            "data": {
                "contract_id": "KXBTC-TEST",
                "side": "yes",
                "price_cents": 51,
                "quantity": 5,
                "trace_id": "trace001",
            },
        },
    ]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return str(tmp_path)


class TestAlphaDecayReport:
    def test_dataclass_fields(self):
        report = AlphaDecayReport(
            mean_initial_edge_cents=8.0,
            mean_edge_at_fill_cents=6.0,
            estimated_half_life_minutes=None,
            n_signals=10,
        )
        assert report.n_signals == 10
        assert report.mean_initial_edge_cents == 8.0

    def test_default_values(self):
        report = AlphaDecayReport()
        assert report.n_signals == 0
        assert report.mean_initial_edge_cents == 0.0


class TestAlphaDecayAnalyzer:
    def test_analyze_returns_report(self, log_dir):
        analyzer = AlphaDecayAnalyzer(log_dir=log_dir)
        report = analyzer.analyze()
        assert isinstance(report, AlphaDecayReport)
        assert report.n_signals >= 0

    def test_empty_log_dir(self, tmp_path):
        analyzer = AlphaDecayAnalyzer(log_dir=str(tmp_path))
        report = analyzer.analyze()
        assert report.n_signals == 0

    def test_edge_at_fill_less_than_initial(self, log_dir):
        """Fill price moved against us -> edge at fill should be <= initial."""
        analyzer = AlphaDecayAnalyzer(log_dir=log_dir)
        report = analyzer.analyze()
        if report.n_signals > 0:
            assert report.mean_edge_at_fill_cents <= report.mean_initial_edge_cents


def _make_signals_df(n: int, base_time: str = "2026-02-23T10:00:00Z", edges=None):
    """Helper: create a signals DataFrame with n rows."""
    base = pd.Timestamp(base_time)
    if edges is None:
        edges = [10] * n
    return pd.DataFrame(
        {
            "timestamp": [base + pd.Timedelta(minutes=i * 10) for i in range(n)],
            "contract_id": [f"KXBTC-{i:03d}" for i in range(n)],
            "side": ["yes"] * n,
            "price_cents": [50] * n,
            "edge_cents": edges,
            "model_prob": [0.60] * n,
            "approved": [True] * n,
            "trace_id": [f"trace{i:03d}" for i in range(n)],
        }
    )


def _make_fills_df(
    n: int,
    base_time: str = "2026-02-23T10:00:00Z",
    delay_minutes=None,
    fill_prices=None,
):
    """Helper: create a fills DataFrame with n rows.

    delay_minutes: list of per-signal delays (in minutes) from signal to fill.
    fill_prices: explicit fill prices; if None, defaults to 55.
    """
    base = pd.Timestamp(base_time)
    if delay_minutes is None:
        delay_minutes = [1.0] * n
    if fill_prices is None:
        fill_prices = [55] * n
    return pd.DataFrame(
        {
            "timestamp": [
                base + pd.Timedelta(minutes=i * 10 + delay_minutes[i]) for i in range(n)
            ],
            "contract_id": [f"KXBTC-{i:03d}" for i in range(n)],
            "side": ["yes"] * n,
            "price_cents": fill_prices,
            "quantity": [5] * n,
            "trace_id": [f"trace{i:03d}" for i in range(n)],
        }
    )


class TestFitHalfLife:
    """Direct tests for _fit_half_life with synthetic DataFrames."""

    def test_half_life_computed_with_exponential_decay(self):
        """Create signal-fill pairs with known exponential decay, verify half-life."""
        n = 20
        true_half_life = 5.0  # minutes
        true_lambda = np.log(2) / true_half_life

        # Varying delays from 0.5 to 10 minutes
        delays = np.linspace(0.5, 10.0, n)

        # initial edge = 10 cents for all signals
        initial_edge = 10.0
        # edge_at_fill = initial_edge * exp(-lambda * delay)
        fill_edges = initial_edge * np.exp(-true_lambda * delays)

        # model_prob = 0.60 => model_cents = 60
        # edge_at_fill = |model_cents - fill_price|
        # fill_price = model_cents - fill_edges (so edge is positive)
        model_cents = 60.0
        fill_prices = model_cents - fill_edges

        base = pd.Timestamp("2026-02-23T10:00:00Z")
        signal_timestamps = [base + pd.Timedelta(minutes=i * 15) for i in range(n)]
        fill_timestamps = [
            base + pd.Timedelta(minutes=i * 15 + delays[i]) for i in range(n)
        ]

        merged = pd.DataFrame(
            {
                "timestamp_signal": signal_timestamps,
                "timestamp_fill": fill_timestamps,
                "edge_cents": [initial_edge] * n,
                "model_prob": [0.60] * n,
                "price_cents_fill": fill_prices.tolist(),
            }
        )

        initial_edges = merged["edge_cents"].abs().astype(float)
        edge_at_fill_series = (
            (merged["model_prob"] * 100).astype(float)
            - merged["price_cents_fill"].astype(float)
        ).abs()

        result = _fit_half_life(merged, initial_edges, edge_at_fill_series)

        assert result is not None
        # Should be close to 5.0 minutes (the true half-life)
        assert abs(result - true_half_life) < 0.5, f"Expected ~5.0, got {result}"

    def test_half_life_none_when_insufficient_data(self):
        """Fewer than _MIN_OBS_FOR_FIT points should return None."""
        n = _MIN_OBS_FOR_FIT - 1  # 4 points
        base = pd.Timestamp("2026-02-23T10:00:00Z")

        merged = pd.DataFrame(
            {
                "timestamp_signal": [base] * n,
                "timestamp_fill": [base + pd.Timedelta(minutes=i + 1) for i in range(n)],
                "edge_cents": [10.0] * n,
            }
        )
        initial_edges = pd.Series([10.0] * n)
        edge_at_fill = pd.Series([5.0] * n)

        result = _fit_half_life(merged, initial_edges, edge_at_fill)
        assert result is None

    def test_half_life_none_when_no_decay(self):
        """Constant edge ratio (no decay) should return None."""
        n = 10
        base = pd.Timestamp("2026-02-23T10:00:00Z")

        merged = pd.DataFrame(
            {
                "timestamp_signal": [base + pd.Timedelta(minutes=i * 5) for i in range(n)],
                "timestamp_fill": [
                    base + pd.Timedelta(minutes=i * 5 + 1) for i in range(n)
                ],
                "edge_cents": [10.0] * n,
            }
        )
        # Edge at fill == initial edge => ratio = 1.0 => ln(1.0) = 0 => slope = 0
        initial_edges = pd.Series([10.0] * n)
        edge_at_fill = pd.Series([10.0] * n)

        result = _fit_half_life(merged, initial_edges, edge_at_fill)
        assert result is None

    def test_half_life_none_when_edge_grows(self):
        """Edge increases over time (negative lambda) should return None."""
        n = 10
        base = pd.Timestamp("2026-02-23T10:00:00Z")
        delays = np.linspace(1.0, 10.0, n)

        merged = pd.DataFrame(
            {
                "timestamp_signal": [base + pd.Timedelta(minutes=i * 5) for i in range(n)],
                "timestamp_fill": [
                    base + pd.Timedelta(minutes=i * 5 + delays[i]) for i in range(n)
                ],
                "edge_cents": [10.0] * n,
            }
        )
        # Edge grows with delay: ratio > 1 for larger delays
        initial_edges = pd.Series([10.0] * n)
        edge_at_fill = pd.Series([10.0 + d * 0.5 for d in delays])

        result = _fit_half_life(merged, initial_edges, edge_at_fill)
        assert result is None

    def test_existing_behavior_preserved_empty_data(self):
        """Empty DataFrames should return the default report."""
        analyzer = AlphaDecayAnalyzer(log_dir="/nonexistent/path")
        # Mock the engine to return empty DataFrames
        with patch.object(analyzer, "_get_engine") as mock_engine:
            engine_instance = mock_engine.return_value
            engine_instance.signals.return_value = pd.DataFrame()
            engine_instance.fills.return_value = pd.DataFrame()
            report = analyzer.analyze()

        assert isinstance(report, AlphaDecayReport)
        assert report.n_signals == 0
        assert report.estimated_half_life_minutes is None
        assert report.mean_initial_edge_cents == 0.0

    def test_half_life_none_when_missing_timestamps(self):
        """Missing timestamp columns should return None."""
        n = 10
        merged = pd.DataFrame(
            {
                "edge_cents": [10.0] * n,
                "no_timestamp_here": range(n),
            }
        )
        initial_edges = pd.Series([10.0] * n)
        edge_at_fill = pd.Series([5.0] * n)

        result = _fit_half_life(merged, initial_edges, edge_at_fill)
        assert result is None

    def test_half_life_none_when_all_same_delay(self):
        """All signals filled at the same delta -> zero std -> None."""
        n = 10
        base = pd.Timestamp("2026-02-23T10:00:00Z")
        same_delay = 2.0

        merged = pd.DataFrame(
            {
                "timestamp_signal": [base + pd.Timedelta(minutes=i * 5) for i in range(n)],
                "timestamp_fill": [
                    base + pd.Timedelta(minutes=i * 5 + same_delay) for i in range(n)
                ],
                "edge_cents": [10.0] * n,
            }
        )
        initial_edges = pd.Series([10.0] * n)
        edge_at_fill = pd.Series([5.0] * n)

        result = _fit_half_life(merged, initial_edges, edge_at_fill)
        assert result is None

    def test_half_life_with_noisy_decay(self):
        """Even with noise, the half-life should be in the right ballpark."""
        n = 50
        true_half_life = 8.0
        true_lambda = np.log(2) / true_half_life

        rng = np.random.RandomState(42)
        delays = np.linspace(0.5, 20.0, n)

        initial_edge = 10.0
        # Add multiplicative noise to the decay
        noise = 1.0 + rng.normal(0, 0.1, n)
        fill_edges = initial_edge * np.exp(-true_lambda * delays) * noise

        base = pd.Timestamp("2026-02-23T10:00:00Z")
        merged = pd.DataFrame(
            {
                "timestamp_signal": [base + pd.Timedelta(minutes=i * 15) for i in range(n)],
                "timestamp_fill": [
                    base + pd.Timedelta(minutes=i * 15 + delays[i]) for i in range(n)
                ],
                "edge_cents": [initial_edge] * n,
            }
        )

        initial_edges = pd.Series([initial_edge] * n)
        edge_at_fill = pd.Series(np.clip(fill_edges, 0.01, None))

        result = _fit_half_life(merged, initial_edges, edge_at_fill)

        assert result is not None
        # With noise, allow wider tolerance
        assert abs(result - true_half_life) < 2.0, f"Expected ~8.0, got {result}"

    def test_half_life_via_analyzer_with_mocked_engine(self):
        """End-to-end: analyzer returns half-life from mocked engine data."""
        n = 15
        true_half_life = 3.0
        true_lambda = np.log(2) / true_half_life

        delays = np.linspace(0.5, 8.0, n)
        initial_edge = 12.0
        fill_edges = initial_edge * np.exp(-true_lambda * delays)

        # model_prob=0.62, model_cents=62, fill_price = 62 - fill_edge
        fill_prices = [62.0 - fe for fe in fill_edges]

        base = pd.Timestamp("2026-02-23T10:00:00Z")
        signal_ts = [base + pd.Timedelta(minutes=i * 10) for i in range(n)]
        fill_ts = [base + pd.Timedelta(minutes=i * 10 + delays[i]) for i in range(n)]

        signals_df = pd.DataFrame(
            {
                "timestamp": signal_ts,
                "contract_id": [f"KXBTC-{i:03d}" for i in range(n)],
                "side": ["yes"] * n,
                "price_cents": [50] * n,
                "edge_cents": [int(initial_edge)] * n,
                "model_prob": [0.62] * n,
                "approved": [True] * n,
                "trace_id": [f"trace{i:03d}" for i in range(n)],
            }
        )
        fills_df = pd.DataFrame(
            {
                "timestamp": fill_ts,
                "contract_id": [f"KXBTC-{i:03d}" for i in range(n)],
                "side": ["yes"] * n,
                "price_cents": [int(round(p)) for p in fill_prices],
                "quantity": [5] * n,
                "trace_id": [f"trace{i:03d}" for i in range(n)],
            }
        )

        analyzer = AlphaDecayAnalyzer(log_dir="/mock")
        with patch.object(analyzer, "_get_engine") as mock_engine:
            engine_instance = mock_engine.return_value
            engine_instance.signals.return_value = signals_df
            engine_instance.fills.return_value = fills_df

            report = analyzer.analyze()

        assert report.n_signals == n
        assert report.estimated_half_life_minutes is not None
        # Integer rounding on fill_prices introduces noise, so wider tolerance
        assert report.estimated_half_life_minutes > 0
        assert report.estimated_half_life_minutes < 20.0

    def test_half_life_zero_initial_edges_ignored(self):
        """Zero initial edges should be excluded from the fit."""
        n = 10
        base = pd.Timestamp("2026-02-23T10:00:00Z")
        delays = np.linspace(1.0, 10.0, n)

        merged = pd.DataFrame(
            {
                "timestamp_signal": [base + pd.Timedelta(minutes=i * 5) for i in range(n)],
                "timestamp_fill": [
                    base + pd.Timedelta(minutes=i * 5 + delays[i]) for i in range(n)
                ],
                "edge_cents": [10.0] * n,
            }
        )
        # Set first 6 initial edges to 0 — only 4 valid remain (< _MIN_OBS_FOR_FIT)
        initial_edges = pd.Series([0.0] * 6 + [10.0] * 4)
        edge_at_fill = pd.Series([5.0] * n)

        result = _fit_half_life(merged, initial_edges, edge_at_fill)
        assert result is None
