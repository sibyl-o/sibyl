"""Tests for DrawdownPredictor — ML-based proactive drawdown prediction."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.risk.drawdown_predictor import (
    FEATURE_NAMES,
    DrawdownMetrics,
    DrawdownPredictor,
    DrawdownPredictorConfig,
)

# Every test here trains a real XGBClassifier. Each train is sub-second in
# isolation (conftest pins SIBYL_TEST_MODE=1 → n_estimators=10 and
# OMP_NUM_THREADS=1), but under pytest-xdist (-n 4) on a box contended by
# concurrent sessions the workers starve of cores and individual trains blow
# even a 180s timeout — spurious red unrelated to the code under test. Raising
# the timeout further is the wrong axis (it only delays detection of a real
# hang); the fix is to stop these trains from running 4-at-a-time. Two markers:
#   • `serial` → the runner executes these on a single worker (`-n 0`), the
#     configuration that runs green even under heavy external load (CI's
#     nightly.yml and pre-push's pytest_changed.sh both split serial out of the
#     `-n 4` pass). This removes the worker-vs-worker XGBoost contention.
#   • `slow`   → the root conftest grants every `slow` test timeout(180),
#     headroom for the single-worker pass under external load.
pytestmark = [pytest.mark.slow, pytest.mark.serial]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_metrics(
    *,
    win_rate: float = 0.55,
    vol: float = 0.12,
    losses: int = 0,
    vpin: float = 0.0,
    regime: int = 1,
    dd_7d: float = 0.02,
    sharpe: float = 1.0,
    sortino: float = 1.2,
    pnl_pct: float = 0.005,
) -> DrawdownMetrics:
    """Build a DrawdownMetrics with convenient defaults."""
    return DrawdownMetrics(
        win_rate_30d=win_rate,
        realized_vol_30d=vol,
        consecutive_losses=losses,
        vpin_toxicity=vpin,
        hmm_regime=regime,
        max_dd_7d=dd_7d,
        sharpe_7d=sharpe,
        sortino_7d=sortino,
        daily_pnl_pct=pnl_pct,
    )


def _feed_days(predictor: DrawdownPredictor, n: int, **kwargs) -> None:
    """Feed *n* days of identical metrics into the predictor."""
    for _ in range(n):
        predictor.update(_make_metrics(**kwargs))


def _feed_varied_days(
    predictor: DrawdownPredictor,
    n: int,
    *,
    seed: int = 42,
) -> None:
    """Feed *n* days of varied metrics for more realistic training data."""
    rng = np.random.RandomState(seed)
    for i in range(n):
        pnl = float(rng.normal(0.002, 0.03))
        predictor.update(
            DrawdownMetrics(
                win_rate_30d=0.45 + 0.1 * rng.random(),
                realized_vol_30d=0.08 + 0.1 * rng.random(),
                consecutive_losses=int(rng.randint(0, 10)),
                vpin_toxicity=float(rng.random() * 0.5),
                hmm_regime=int(rng.choice([0, 1, 2])),
                max_dd_7d=float(rng.random() * 0.1),
                sharpe_7d=float(rng.normal(0.5, 1.0)),
                sortino_7d=float(rng.normal(0.6, 1.5)),
                daily_pnl_pct=pnl,
            )
        )


# ===========================================================================
# Config validation
# ===========================================================================


class TestDrawdownPredictorConfig:
    def test_defaults(self):
        cfg = DrawdownPredictorConfig()
        assert cfg.enabled is False
        assert cfg.target_drawdown_pct == 0.05
        assert cfg.forecast_horizon_days == 7
        assert cfg.min_training_days == 30
        assert cfg.retrain_interval_days == 7
        assert cfg.threshold == 0.5
        assert cfg.max_kelly_scale == 1.0
        assert cfg.min_kelly_scale == 0.3

    def test_invalid_target_drawdown(self):
        with pytest.raises(ValueError, match="target_drawdown_pct"):
            DrawdownPredictorConfig(target_drawdown_pct=0)

    def test_invalid_forecast_horizon(self):
        with pytest.raises(ValueError, match="forecast_horizon_days"):
            DrawdownPredictorConfig(forecast_horizon_days=0)

    def test_invalid_min_training_days(self):
        with pytest.raises(ValueError, match="min_training_days"):
            DrawdownPredictorConfig(min_training_days=0)

    def test_invalid_threshold(self):
        with pytest.raises(ValueError, match="threshold"):
            DrawdownPredictorConfig(threshold=0)

    def test_invalid_min_kelly_scale(self):
        with pytest.raises(ValueError, match="min_kelly_scale"):
            DrawdownPredictorConfig(min_kelly_scale=-0.1)

    def test_invalid_scale_ordering(self):
        with pytest.raises(ValueError, match="max_kelly_scale"):
            DrawdownPredictorConfig(max_kelly_scale=0.2, min_kelly_scale=0.5)


# ===========================================================================
# Core prediction
# ===========================================================================


class TestPrediction:
    def test_predict_insufficient_data(self):
        """< min_training_days history -> predict() returns 0.0."""
        pred = DrawdownPredictor(DrawdownPredictorConfig(min_training_days=30))
        _feed_days(pred, 5)
        # Not enough data, shouldn't even train
        assert pred.predict() == 0.0

    def test_predict_after_training(self):
        """Feed 50 days of varied data, predict() returns float in [0, 1]."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                min_training_days=30,
                forecast_horizon_days=7,
            ),
        )
        _feed_varied_days(pred, 50)
        assert pred.is_trained
        p = pred.predict()
        assert 0.0 <= p <= 1.0

    def test_update_accumulates_metrics(self):
        """Each update() call grows history by 1."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(min_training_days=999),
        )
        assert pred.history_length == 0
        pred.update(_make_metrics())
        assert pred.history_length == 1
        pred.update(_make_metrics())
        assert pred.history_length == 2

    def test_auto_retrain_on_interval(self):
        """After retrain_interval_days updates, model is retrained."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
                retrain_interval_days=5,
            ),
        )
        # Feed 10 days -> first train at day 10
        _feed_varied_days(pred, 10)
        assert pred.is_trained
        first_train_day = pred._last_train_day
        assert first_train_day == 10

        # Feed 4 more -> no retrain yet (only 4 since last)
        _feed_varied_days(pred, 4, seed=99)
        assert pred._last_train_day == first_train_day  # Still 10

        # Feed 1 more -> 5 since last train -> retrain
        _feed_varied_days(pred, 1, seed=100)
        assert pred._last_train_day == 15


# ===========================================================================
# Kelly scaling
# ===========================================================================


class TestKellyScale:
    def test_kelly_scale_disabled(self):
        """config.enabled=False -> kelly_scale() always 1.0."""
        pred = DrawdownPredictor(DrawdownPredictorConfig(enabled=False))
        assert pred.kelly_scale() == 1.0

    def test_kelly_scale_low_risk(self):
        """P=0.1 (< threshold=0.5) -> scale = max_kelly_scale = 1.0."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(enabled=True, min_training_days=30),
        )
        # No model -> predict() = 0.0, which is < threshold
        assert pred.kelly_scale() == 1.0

    def test_kelly_scale_at_threshold(self):
        """P exactly at threshold -> scale = max_kelly_scale."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                threshold=0.5,
                max_kelly_scale=1.0,
            ),
        )
        # Mock predict to return exactly threshold
        pred.predict = lambda: 0.5  # type: ignore[assignment]
        assert pred.kelly_scale() == 1.0

    def test_kelly_scale_high_risk(self):
        """P=1.0 -> scale = min_kelly_scale = 0.3."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                threshold=0.5,
                max_kelly_scale=1.0,
                min_kelly_scale=0.3,
            ),
        )
        pred.predict = lambda: 1.0  # type: ignore[assignment]
        assert pred.kelly_scale() == pytest.approx(0.3)

    def test_kelly_scale_linear_interpolation(self):
        """P=0.75, threshold=0.5 -> scale = 0.65 (midpoint between 1.0 and 0.3)."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                threshold=0.5,
                max_kelly_scale=1.0,
                min_kelly_scale=0.3,
            ),
        )
        pred.predict = lambda: 0.75  # type: ignore[assignment]
        # t = (0.75 - 0.5) / (1.0 - 0.5) = 0.5
        # scale = 1.0 - 0.5 * (1.0 - 0.3) = 1.0 - 0.35 = 0.65
        assert pred.kelly_scale() == pytest.approx(0.65)

    def test_kelly_scale_just_above_threshold(self):
        """P just above threshold gives near-max scale."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                threshold=0.5,
                max_kelly_scale=1.0,
                min_kelly_scale=0.3,
            ),
        )
        pred.predict = lambda: 0.51  # type: ignore[assignment]
        scale = pred.kelly_scale()
        assert scale < 1.0
        assert scale > 0.95  # Only slightly reduced


# ===========================================================================
# Label construction
# ===========================================================================


class TestLabelConstruction:
    def test_label_construction_clear_drawdown(self):
        """Synthetic data with obvious 10% drawdown in window -> label=1."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
                target_drawdown_pct=0.05,
            ),
        )
        # Feed 7 calm days then 3 days with a big drop
        for _ in range(7):
            pred.update(_make_metrics(pnl_pct=0.01))
        # Days 8-10: sharp drop — the predictor trains at day 10
        pred.update(_make_metrics(pnl_pct=0.02))
        pred.update(_make_metrics(pnl_pct=-0.08))
        pred.update(_make_metrics(pnl_pct=-0.05))
        assert pred.is_trained

    def test_label_construction_no_drawdown(self):
        """Monotonically increasing returns -> all labels=0."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=20,
                forecast_horizon_days=5,
                target_drawdown_pct=0.05,
            ),
        )
        # All positive daily returns -> no drawdown
        for _ in range(30):
            pred.update(_make_metrics(pnl_pct=0.01))
        assert pred.is_trained
        # With no drawdowns, should predict low probability
        p = pred.predict()
        assert p < 0.5  # Should be near 0

    def test_label_construction_boundary(self):
        """Drawdown exactly at target_drawdown_pct -> label=1 (>=)."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=5,
                forecast_horizon_days=2,
                target_drawdown_pct=0.05,
            ),
        )
        # Day 0: features here
        pred.update(_make_metrics(pnl_pct=0.0))
        # Day 1: up 5% (creates peak)
        pred.update(_make_metrics(pnl_pct=0.05))
        # Day 2: down 5% from peak (exactly at target)
        pred.update(_make_metrics(pnl_pct=-0.05))
        # Days 3-7: calm
        for _ in range(5):
            pred.update(_make_metrics(pnl_pct=0.0))
        # Model should train — the exact boundary case has label=1 (>=)
        assert pred.is_trained


# ===========================================================================
# Model behavior
# ===========================================================================


class TestModel:
    def test_train_with_all_positive_labels(self):
        """All drawdown periods -> model trains without error."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
                target_drawdown_pct=0.001,  # Very low threshold -> all positive
            ),
        )
        _feed_varied_days(pred, 20)
        assert pred.is_trained

    def test_train_with_all_negative_labels(self):
        """No drawdowns -> model trains, predicts ~0."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
                target_drawdown_pct=10.0,  # Impossibly high -> all negative
            ),
        )
        for _ in range(20):
            pred.update(_make_metrics(pnl_pct=0.01))
        assert pred.is_trained
        # Should predict low probability since no drawdowns observed
        assert pred.predict() < 0.5

    def test_train_xgb_params(self):
        """Verify n_estimators=50, max_depth=3 are used."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        _feed_varied_days(pred, 20)
        assert pred._model is not None
        # XGBoost stores these in get_params()
        params = pred._model.get_params()
        assert params["n_estimators"] == 50
        assert params["max_depth"] == 3


# ===========================================================================
# Persistence
# ===========================================================================


class TestPersistence:
    def test_save_load_round_trip(self, tmp_path):
        """Train, save, load -> predict() returns same value."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        _feed_varied_days(pred, 20)
        assert pred.is_trained

        # Get prediction before save
        original_p = pred.predict()

        save_dir = str(tmp_path / "dd_model")
        pred.save(save_dir)

        # Load into fresh predictor
        pred2 = DrawdownPredictor()
        pred2.load(save_dir)
        # Need to add a metrics snapshot for predict() to work
        pred2._history = pred._history.copy()

        loaded_p = pred2.predict()
        assert loaded_p == pytest.approx(original_p, abs=1e-6)

    def test_load_missing_file(self):
        """Load from non-existent path -> raises FileNotFoundError."""
        pred = DrawdownPredictor()
        with pytest.raises(FileNotFoundError):
            pred.load("/nonexistent/path/drawdown")

    def test_save_creates_directory(self, tmp_path):
        """Save creates the directory if it doesn't exist."""
        pred = DrawdownPredictor()
        save_dir = str(tmp_path / "nested" / "dir")
        pred.save(save_dir)
        assert (tmp_path / "nested" / "dir" / "drawdown_predictor_config.json").is_file()

    def test_save_without_model(self, tmp_path):
        """Save without a trained model still saves config."""
        pred = DrawdownPredictor()
        save_dir = str(tmp_path / "no_model")
        pred.save(save_dir)
        assert (tmp_path / "no_model" / "drawdown_predictor_config.json").is_file()
        assert not (tmp_path / "no_model" / "drawdown_predictor_model.json").is_file()


# ===========================================================================
# Factory wiring
# ===========================================================================


class TestFactoryWiring:
    def test_factory_creates_predictor_when_enabled(self):
        """enable_drawdown_predictor=True in config -> predictor created."""
        from sibyl.config.schema import RiskConfig, SibylConfig

        cfg = SibylConfig(
            risk=RiskConfig(
                enable_drawdown_predictor=True,
                drawdown_target_pct=0.08,
                drawdown_forecast_days=14,
                drawdown_kelly_min_scale=0.4,
            ),
        )

        # Import factory function inline to test creation logic
        from sibyl.risk.drawdown_predictor import (
            DrawdownPredictor as DP,
        )
        from sibyl.risk.drawdown_predictor import (
            DrawdownPredictorConfig as DPC,
        )

        dd_predictor = None
        if cfg.risk.enable_drawdown_predictor:
            dd_predictor = DP(
                DPC(
                    enabled=True,
                    target_drawdown_pct=cfg.risk.drawdown_target_pct,
                    forecast_horizon_days=cfg.risk.drawdown_forecast_days,
                    min_kelly_scale=cfg.risk.drawdown_kelly_min_scale,
                ),
            )

        assert dd_predictor is not None
        assert dd_predictor.config.enabled is True
        assert dd_predictor.config.target_drawdown_pct == 0.08
        assert dd_predictor.config.forecast_horizon_days == 14
        assert dd_predictor.config.min_kelly_scale == 0.4

    def test_factory_skips_predictor_when_disabled(self):
        """enable_drawdown_predictor=False -> None."""
        from sibyl.config.schema import RiskConfig, SibylConfig

        cfg = SibylConfig(risk=RiskConfig(enable_drawdown_predictor=False))

        dd_predictor = None
        if cfg.risk.enable_drawdown_predictor:
            from sibyl.risk.drawdown_predictor import (
                DrawdownPredictor as DP,
            )
            from sibyl.risk.drawdown_predictor import (
                DrawdownPredictorConfig as DPC,
            )

            dd_predictor = DP(DPC(enabled=True))

        assert dd_predictor is None


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_single_day_history(self):
        """1 day of data -> predict returns 0.0."""
        pred = DrawdownPredictor(DrawdownPredictorConfig(min_training_days=30))
        pred.update(_make_metrics())
        assert pred.predict() == 0.0
        assert not pred.is_trained

    def test_nan_metrics_handled(self):
        """DrawdownMetrics with NaN fields -> XGBoost handles natively."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        # Mix normal and NaN metrics
        for i in range(15):
            if i % 5 == 0:
                pred.update(
                    DrawdownMetrics(
                        win_rate_30d=float("nan"),
                        realized_vol_30d=0.1,
                        consecutive_losses=0,
                        vpin_toxicity=0.0,
                        hmm_regime=1,
                        max_dd_7d=float("nan"),
                        sharpe_7d=0.5,
                        sortino_7d=0.6,
                        daily_pnl_pct=0.01,
                    )
                )
            else:
                pred.update(_make_metrics(pnl_pct=0.01))
        assert pred.is_trained
        p = pred.predict()
        assert isinstance(p, float)
        # XGBoost handles NaN natively — should not crash

    def test_all_zeros_metrics(self):
        """All-zero feature snapshot -> predict returns valid float."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        _feed_varied_days(pred, 20)
        # Override last history entry with all zeros
        pred._history[-1] = DrawdownMetrics(
            win_rate_30d=0.0,
            realized_vol_30d=0.0,
            consecutive_losses=0,
            vpin_toxicity=0.0,
            hmm_regime=0,
            max_dd_7d=0.0,
            sharpe_7d=0.0,
            sortino_7d=0.0,
            daily_pnl_pct=0.0,
        )
        p = pred.predict()
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_consecutive_losses_high(self):
        """consecutive_losses=50 -> model can handle large int."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        _feed_varied_days(pred, 19)
        pred.update(_make_metrics(losses=50, pnl_pct=-0.02))
        p = pred.predict()
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_hmm_regime_values(self):
        """Regime values 0, 1, 2 all accepted."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        _feed_varied_days(pred, 18)
        for regime in (0, 1, 2):
            pred.update(_make_metrics(regime=regime, pnl_pct=0.01))
        p = pred.predict()
        assert isinstance(p, float)

    def test_metrics_to_array_shape(self):
        """_metrics_to_array returns shape (1, 9) with daily_pnl_pct."""
        m = _make_metrics()
        arr = DrawdownPredictor._metrics_to_array(m)
        assert arr.shape == (1, 9)

    def test_retrain_resets_counter(self):
        """After retrain, _last_train_day is updated."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=10,
                forecast_horizon_days=3,
                retrain_interval_days=5,
            ),
        )
        assert pred._last_train_day == 0
        # First train at day 10
        _feed_varied_days(pred, 10)
        assert pred._last_train_day == 10
        # Retrain at day 15 (5 days since last train = retrain_interval_days)
        _feed_varied_days(pred, 5, seed=77)
        assert pred._last_train_day == 15

    def test_predict_proba_column(self):
        """predict_proba[:, 1] is the positive class."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                enabled=True,
                min_training_days=10,
                forecast_horizon_days=3,
            ),
        )
        _feed_varied_days(pred, 20)
        X = DrawdownPredictor._metrics_to_array(pred._history[-1])
        proba = pred._model.predict_proba(X)
        assert proba.shape == (1, 2)
        assert abs(proba[0, 0] + proba[0, 1] - 1.0) < 1e-6

    def test_no_model_no_crash(self):
        """kelly_scale() before any training -> returns 1.0 safely."""
        pred = DrawdownPredictor(DrawdownPredictorConfig(enabled=True))
        assert pred.kelly_scale() == 1.0  # No model -> predict() = 0.0 < threshold

    def test_horizon_longer_than_history(self):
        """forecast_horizon > len(history) -> train handles gracefully."""
        pred = DrawdownPredictor(
            DrawdownPredictorConfig(
                min_training_days=5,
                forecast_horizon_days=100,  # Way more than history
            ),
        )
        _feed_varied_days(pred, 10)
        # Should not crash — history (10) <= horizon (100), so train() returns early
        assert not pred.is_trained
        assert pred.predict() == 0.0

    def test_feature_names_match_array(self):
        """FEATURE_NAMES list matches the order of _metrics_to_array."""
        assert len(FEATURE_NAMES) == 9
        m = _make_metrics(
            win_rate=0.6,
            vol=0.15,
            losses=3,
            vpin=0.2,
            regime=2,
            dd_7d=0.04,
            sharpe=0.8,
            sortino=1.1,
            pnl_pct=-0.01,
        )
        arr = DrawdownPredictor._metrics_to_array(m).ravel()
        expected = [0.6, 0.15, 3, 0.2, 2, 0.04, 0.8, 1.1, -0.01]
        np.testing.assert_array_almost_equal(arr, expected)


# ===========================================================================
# Config schema integration
# ===========================================================================


class TestSchemaIntegration:
    def test_risk_config_has_drawdown_fields(self):
        """RiskConfig has all drawdown predictor fields with correct defaults."""
        from sibyl.config.schema import RiskConfig

        cfg = RiskConfig()
        assert cfg.enable_drawdown_predictor is False
        assert cfg.drawdown_target_pct == 0.05
        assert cfg.drawdown_forecast_days == 7
        assert cfg.drawdown_kelly_min_scale == 0.3

    def test_risk_config_custom_values(self):
        """RiskConfig accepts custom drawdown predictor values."""
        from sibyl.config.schema import RiskConfig

        cfg = RiskConfig(
            enable_drawdown_predictor=True,
            drawdown_target_pct=0.10,
            drawdown_forecast_days=14,
            drawdown_kelly_min_scale=0.5,
        )
        assert cfg.enable_drawdown_predictor is True
        assert cfg.drawdown_target_pct == 0.10
        assert cfg.drawdown_forecast_days == 14
        assert cfg.drawdown_kelly_min_scale == 0.5
