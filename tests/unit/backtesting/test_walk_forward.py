"""Tests for walk-forward backtester."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.backtesting.walk_forward import (
    WalkForwardBacktester,
    WalkForwardConfig,
)


@pytest.fixture
def default_bt() -> WalkForwardBacktester:
    return WalkForwardBacktester()


@pytest.fixture
def small_bt() -> WalkForwardBacktester:
    """Small windows for unit testing."""
    cfg = WalkForwardConfig(
        train_bars=50,
        test_bars=20,
        embargo_bars=2,
        anchored=True,
        min_train_bars=30,
    )
    return WalkForwardBacktester(cfg)


@pytest.fixture
def sample_data():
    rng = np.random.default_rng(42)
    n = 200
    preds = rng.uniform(0.3, 0.7, size=n)
    labels = (preds + rng.normal(0, 0.15, size=n) > 0.5).astype(int)
    return preds, labels


class TestWalkForwardConfig:
    def test_defaults(self):
        cfg = WalkForwardConfig()
        assert cfg.train_bars == 252
        assert cfg.test_bars == 63
        assert cfg.embargo_bars == 5
        assert cfg.anchored is True
        assert cfg.min_train_bars == 126

    def test_frozen(self):
        cfg = WalkForwardConfig()
        with pytest.raises(AttributeError):
            cfg.train_bars = 100  # type: ignore[misc]


class TestGenerateFolds:
    def test_anchored_folds(self, small_bt):
        folds = small_bt.generate_folds(200)
        assert len(folds) > 0
        # All train starts should be 0 for anchored
        for tr_s, tr_e, te_s, te_e in folds:
            assert tr_s == 0
            assert te_s == tr_e + 2  # embargo=2
            assert te_e > te_s

    def test_rolling_folds(self):
        cfg = WalkForwardConfig(
            train_bars=50,
            test_bars=20,
            embargo_bars=2,
            anchored=False,
            min_train_bars=30,
        )
        bt = WalkForwardBacktester(cfg)
        folds = bt.generate_folds(200)
        assert len(folds) > 0
        # Train starts should advance
        starts = [f[0] for f in folds]
        assert starts[0] == 0
        if len(starts) > 1:
            assert starts[1] > starts[0]

    def test_embargo_gap(self, small_bt):
        folds = small_bt.generate_folds(200)
        for _, tr_e, te_s, _ in folds:
            assert te_s - tr_e == 2

    def test_too_few_bars(self):
        cfg = WalkForwardConfig(train_bars=100, test_bars=50, embargo_bars=5)
        bt = WalkForwardBacktester(cfg)
        folds = bt.generate_folds(50)
        assert len(folds) == 0

    def test_exact_fit(self):
        cfg = WalkForwardConfig(
            train_bars=10,
            test_bars=5,
            embargo_bars=0,
            anchored=True,
            min_train_bars=5,
        )
        bt = WalkForwardBacktester(cfg)
        folds = bt.generate_folds(15)
        assert len(folds) == 1
        assert folds[0] == (0, 10, 10, 15)

    def test_custom_step_bars(self):
        cfg = WalkForwardConfig(
            train_bars=50,
            test_bars=20,
            embargo_bars=2,
            anchored=True,
            min_train_bars=30,
            step_bars=10,
        )
        bt = WalkForwardBacktester(cfg)
        folds = bt.generate_folds(200)
        # With step=10, more folds than step=20
        assert len(folds) >= 2

    def test_partial_last_fold(self):
        cfg = WalkForwardConfig(
            train_bars=10,
            test_bars=20,
            embargo_bars=0,
            anchored=True,
            min_train_bars=5,
        )
        bt = WalkForwardBacktester(cfg)
        folds = bt.generate_folds(25)
        # 25 bars: train=0-10, test=10-25 (partial, only 15 bars not 20)
        assert len(folds) >= 1
        last = folds[-1]
        assert last[3] == 25


class TestRun:
    def test_basic_run(self, small_bt, sample_data):
        preds, labels = sample_data
        result = small_bt.run(preds, labels)
        assert result.n_folds > 0
        assert result.total_oos_bars > 0
        assert 0.0 <= result.oos_accuracy <= 1.0
        assert result.oos_brier >= 0.0

    def test_fold_results(self, small_bt, sample_data):
        preds, labels = sample_data
        result = small_bt.run(preds, labels)
        for fold in result.folds:
            assert fold.n_test > 0
            assert 0.0 <= fold.accuracy <= 1.0
            assert fold.brier >= 0.0
            assert len(fold.predictions) == fold.n_test
            assert len(fold.labels) == fold.n_test

    def test_with_pnl(self, small_bt, sample_data):
        preds, labels = sample_data
        pnl = np.random.default_rng(42).normal(0.001, 0.02, size=len(preds))
        result = small_bt.run(preds, labels, pnl=pnl)
        assert result.n_folds > 0
        assert isinstance(result.oos_sharpe, float)

    def test_length_mismatch_raises(self, small_bt):
        with pytest.raises(ValueError, match="length mismatch"):
            small_bt.run(
                predictions=[0.5, 0.6],
                labels=[1, 0, 1],
            )

    def test_summary(self, small_bt, sample_data):
        preds, labels = sample_data
        result = small_bt.run(preds, labels)
        summary = result.summary()
        assert "n_folds" in summary
        assert "oos_accuracy" in summary
        assert "oos_sharpe" in summary
        assert "degradation_ratio" in summary

    def test_degradation_ratio(self, small_bt, sample_data):
        preds, labels = sample_data
        result = small_bt.run(preds, labels)
        assert result.degradation_ratio > 0

    def test_empty_data(self):
        cfg = WalkForwardConfig(train_bars=100, test_bars=50, embargo_bars=5)
        bt = WalkForwardBacktester(cfg)
        result = bt.run(predictions=[], labels=[])
        assert result.n_folds == 0
        assert result.oos_accuracy == 0.0

    def test_oos_max_drawdown(self, small_bt, sample_data):
        preds, labels = sample_data
        result = small_bt.run(preds, labels)
        assert result.oos_max_drawdown_pct >= 0.0

    def test_all_correct_predictions(self, small_bt):
        n = 200
        preds = np.array([0.8] * n)
        labels = np.ones(n, dtype=int)
        result = small_bt.run(preds, labels)
        assert result.oos_accuracy == pytest.approx(1.0)

    def test_all_wrong_predictions(self, small_bt):
        n = 200
        preds = np.array([0.2] * n)
        labels = np.ones(n, dtype=int)
        result = small_bt.run(preds, labels)
        assert result.oos_accuracy == pytest.approx(0.0)

    def test_list_inputs(self, small_bt):
        preds = [0.6] * 200
        labels = [1] * 200
        result = small_bt.run(preds, labels)
        assert result.n_folds > 0


class TestSimplePnL:
    def test_correct_bet_positive(self):
        pnl = WalkForwardBacktester._simple_pnl(
            np.array([0.7]),
            np.array([1]),
        )
        assert pnl[0] > 0

    def test_wrong_bet_negative(self):
        pnl = WalkForwardBacktester._simple_pnl(
            np.array([0.7]),
            np.array([0]),
        )
        assert pnl[0] < 0

    def test_no_edge_zero(self):
        pnl = WalkForwardBacktester._simple_pnl(
            np.array([0.51]),
            np.array([1]),
        )
        assert pnl[0] == 0.0
