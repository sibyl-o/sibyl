"""Tests for crypto model trainer and ML pipeline E2E."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.data.schema import PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.domains.crypto.trainer import CryptoModelTrainer


def _has_torch() -> bool:
    try:
        import torch  # noqa: F401

        return True
    except ImportError:
        return False


def _generate_price_data(
    n: int = 500,
    start_price: float = 50000.0,
) -> list[PriceBar]:
    """Generate synthetic daily BTC price bars."""
    rng = np.random.default_rng(42)
    bars = []
    price = start_price
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        bars.append(
            PriceBar(
                timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                open=price * (1 + rng.normal(0, 0.003)),
                high=price * (1 + abs(rng.normal(0, 0.01))),
                low=price * (1 - abs(rng.normal(0, 0.01))),
                close=price,
                volume=float(rng.uniform(100, 1000)),
            )
        )
    return bars


@pytest.mark.slow
class TestTrainer:
    # Trains a real model; the global 30s pytest-timeout flaked under
    # self-hosted-runner CPU contention (audit 2026-05-29). Give it headroom.
    @pytest.mark.timeout(120)
    def test_train_produces_metrics(self, tmp_path):
        """Train on synthetic data and verify metrics are returned."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        # Generate 500 days of BTC data (2023-01 through 2024-06+)
        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],  # Reduced grid for speed
            expiry_days=[3, 7],
        )

        assert "accuracy" in metrics
        assert "auc" in metrics
        assert "brier" in metrics
        assert "n_train" in metrics
        assert "n_val" in metrics
        assert "n_val_es" in metrics
        assert "n_val_cal_prune" in metrics
        assert "n_val_cal_calibrate" in metrics
        assert metrics["n_train"] > 0
        assert metrics["n_val"] > 0
        assert metrics["n_val_es"] > 0
        assert metrics["n_val_cal_prune"] > 0
        assert metrics["n_val_cal_calibrate"] > 0
        assert (
            metrics["n_val_es"] + metrics["n_val_cal_prune"] + metrics["n_val_cal_calibrate"]
            == metrics["n_val"]
        )
        assert 0.0 < metrics["accuracy"] < 1.0
        assert 0.0 < metrics["auc"] < 1.0

    def test_val_window_days_advances_cutoff(self, tmp_path, monkeypatch):
        """Pin the rolling-window mode added 2026-05-02.

        Pre-fix: val_year was the only knob and froze train data at
        Jan 1 of current year. Hourly retrains produced bit-identical
        models for 7+ days because new bars only entered val_df.
        With val_window_days=N, the cutoff = today − N days, so each
        retrain advances train as time passes.
        """
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        # Pin "now" to a date inside the synthetic series (2023-01-01
        # + 400d ≈ 2024-02-04) so val_window_days carves a real split.
        from datetime import datetime as real_datetime

        fake_now = real_datetime(2024, 2, 4, tzinfo=UTC)

        class _FakeDatetime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now if tz is None else fake_now.astimezone(tz)

        monkeypatch.setattr("sibyl.domains.crypto.trainer.datetime", _FakeDatetime)

        metrics = trainer.train(
            assets=["BTC"],
            val_window_days=120,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )
        # val cutoff = 2024-02-04 - 120d = 2023-10-07
        # train = days before 2023-10-07 (~280 days), val = days after (~120 days)
        # both must be non-empty.
        assert metrics["n_train"] > 0
        assert metrics["n_val"] > 0
        assert "accuracy" in metrics

    def test_four_way_split_sizes(self, tmp_path):
        """Verify val is split into 60% ES, 28% prune, 12% calibrate."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        n_val = metrics["n_val"]
        n_val_es = metrics["n_val_es"]
        n_val_cal_prune = metrics["n_val_cal_prune"]
        n_val_cal_calibrate = metrics["n_val_cal_calibrate"]

        # 60/28/12 split (integer truncation may shift by 1)
        expected_es = int(n_val * 0.6)
        expected_prune_cutoff = expected_es + int(n_val * 0.28)
        assert n_val_es == expected_es
        assert n_val_cal_prune == expected_prune_cutoff - expected_es
        assert n_val_cal_calibrate == n_val - expected_prune_cutoff
        assert n_val_es + n_val_cal_prune + n_val_cal_calibrate == n_val

    def test_insufficient_val_raises(self, tmp_path):
        """Tiny val data that can't support 3-way split raises ValueError."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        # Generate only ~100 days — val will have very few samples
        # with very restrictive grid, should produce < 2 val samples
        bars = _generate_price_data(100)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        # val_year=2023 with only 100 days starting 2023-01-01 means
        # everything is in val (train empty). This triggers the first check.
        with pytest.raises(ValueError):
            trainer.train(
                assets=["BTC"],
                val_year=2023,
                strike_pcts=[0.95],
                expiry_days=[7],
            )

    def test_model_files_saved(self, tmp_path):
        """Verify model artifacts are written to disk."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
        )

        assert (output_dir / "model.json").exists()
        assert (output_dir / "features.json").exists()
        assert (output_dir / "metrics.json").exists()
        # Platt calibration should be saved
        assert (output_dir / "platt.json").exists()
        platt = json.loads((output_dir / "platt.json").read_text())
        assert "coef" in platt
        assert "intercept" in platt
        assert isinstance(platt["coef"], float)
        assert isinstance(platt["intercept"], float)
        # Feature importance should be saved
        assert (output_dir / "feature_importance.json").exists()
        importance = json.loads((output_dir / "feature_importance.json").read_text())
        assert len(importance) > 0
        assert all(isinstance(v, float) for v in importance.values())

    def test_early_stopping_fewer_trees(self, tmp_path):
        """Early stopping should use fewer than max estimators."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        # best_iteration is 0-indexed, should be less than max n_estimators
        from sibyl.domains.crypto.trainer import _DEFAULT_PARAMS, _TEST_PARAMS, _TESTING

        n_est = _TEST_PARAMS["n_estimators"] if _TESTING else _DEFAULT_PARAMS["n_estimators"]
        assert "best_iteration" in metrics
        assert 0 <= metrics["best_iteration"] <= n_est - 1

    def test_feature_pruning_removes_low_importance(self, tmp_path):
        """Features below min_feature_importance should be pruned."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
            min_feature_importance=0.005,
        )

        # Some features should have been pruned
        assert metrics["n_features"] <= metrics["n_features_original"]
        assert metrics["n_pruned"] >= 0
        # Saved features.json should match pruned count
        features = json.loads((output_dir / "features.json").read_text())
        assert len(features) == metrics["n_features"]

    def test_no_pruning_when_disabled(self, tmp_path):
        """min_feature_importance=0 should skip pruning."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
        )

        assert metrics["n_features"] == metrics["n_features_original"]
        assert metrics["n_pruned"] == 0

    def test_tune_selects_params(self, tmp_path):
        """Tuning should select best params and include them in metrics."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(600)  # Need 3 years for CV folds
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            tune=True,
            min_feature_importance=0,  # Skip pruning for speed
        )

        from sibyl.domains.crypto.trainer import _TESTING

        assert "tuned_params" in metrics
        tuned = metrics["tuned_params"]
        if _TESTING:
            assert tuned == {}  # Grid search skipped in test mode
        else:
            assert "max_depth" in tuned
            assert tuned["max_depth"] in [5, 6, 7]

    def test_fg_excluded_by_default(self, tmp_path):
        """Fear & Greed data not loaded when include_fear_greed=False (default)."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        # Save some F&G data that should NOT be used
        from sibyl.domains.crypto.data.schema import FearGreedPoint

        fg_points = [
            FearGreedPoint(
                timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                value=50,
                classification="Neutral",
            )
            for i in range(500)
        ]
        store.save_fear_greed(fg_points)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        # Default: include_fear_greed=False
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,  # No pruning to keep all 53 features
        )
        assert metrics["accuracy"] > 0  # Training succeeded

    def test_pretrain_only_short_circuits_xgb(self, tmp_path):
        """Stage 3f: --pretrain-only short-circuits before XGBoost. Verifies
        the trainer returns the pretrain summary dict and never invokes
        the XGBoost fit path. train_dl_experts is patched so the test
        doesn't depend on torch / hmmlearn / actual MAE wiring."""
        from unittest.mock import patch

        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        # Patch the dl_experts entry point to a no-op so the test runs
        # without torch installed and without actually pretraining.
        with patch("sibyl.domains.crypto.training.dl_experts.train_dl_experts") as mock_train_dl:
            mock_train_dl.return_value = None
            result = trainer.train(
                assets=["BTC"],
                val_year=2024,
                strike_pcts=[0.95, 1.05],
                expiry_days=[3, 7],
                pretrain_only=True,
            )

        # Pretrain-only result shape — no accuracy/auc/brier
        assert result["pretrain_only"] is True
        assert result["n_train"] > 0
        assert result["n_features"] > 0
        assert result["output_dir"] == str(output_dir)
        # XGBoost-side keys are NOT in the result
        assert "accuracy" not in result
        assert "auc" not in result
        # train_dl_experts was called with use_pretrain=True and only
        # that flag (no other DL experts)
        assert mock_train_dl.called
        kwargs = mock_train_dl.call_args.kwargs
        assert kwargs["use_pretrain"] is True
        # No XGBoost output files should have been written
        assert not (output_dir / "model.json").exists()
        assert not (output_dir / "feature_names.json").exists()

    def test_no_data_raises(self, tmp_path):
        """Empty store should raise ValueError."""
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "empty"),
            output_dir=str(tmp_path / "model"),
        )
        with pytest.raises(ValueError, match="No training samples"):
            trainer.train(assets=["BTC"], val_year=2024)


@pytest.mark.slow
class TestMLPipelineE2E:
    """End-to-end: generate data → train → save → load → predict."""

    def test_train_then_predict(self, tmp_path):
        """Full pipeline: trainer saves model, CryptoPredictionModel loads it."""
        data_dir = tmp_path / "data"
        model_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        # Generate 500 days of BTC data
        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        # Train
        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(model_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )
        assert metrics["n_train"] > 0

        # Verify artifacts exist
        assert (model_dir / "model.json").exists()
        assert (model_dir / "features.json").exists()
        feature_names = json.loads((model_dir / "features.json").read_text())
        # Pruning may reduce features from 53; at least core features remain
        assert len(feature_names) >= 10
        assert len(feature_names) <= 53

        # Load into CryptoPredictionModel
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model.is_ml

        # Build price DataFrame from the same bars
        prices = pd.DataFrame(
            [
                {
                    "timestamp": pd.Timestamp(b.timestamp),
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                }
                for b in bars
            ]
        )

        # Predict — should use ML path
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-240601-T55000",
            extra={
                "asset": "BTC",
                "strike": 55_000,
                "expiry_year": 2024,
                "expiry_month": 6,
                "expiry_day": 1,
            },
        )
        as_of = datetime(2024, 5, 1, tzinfo=UTC)
        result = model.predict_full(
            "KXBTC-240601-T55000",
            meta,
            prices=prices,
            as_of=as_of,
        )

        assert result["model_type"] == "crypto_ml"
        assert 0.01 <= result["probability"] <= 0.99
        assert result["n_features"] == len(feature_names)

    def test_plugin_loads_trained_model(self, tmp_path):
        """DomainPlugin.get_model() loads trained XGBoost when available."""
        data_dir = tmp_path / "data"
        model_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(model_dir),
        )
        trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
        )

        # Use the plugin interface
        from sibyl.domains.crypto.plugin import CryptoDomainPlugin

        plugin = CryptoDomainPlugin(model_dir=str(model_dir))
        model = plugin.get_model()
        model.load()

        assert isinstance(model, CryptoPredictionModel)
        assert model.is_ml


@pytest.mark.slow
class TestDuckDBFastPath:
    """Verify DuckDB and pandas paths produce equivalent training samples."""

    def test_duckdb_pandas_label_parity(self, tmp_path):
        """Labels from DuckDB LEAD() must match labels from Python loop."""
        pytest.importorskip("duckdb")

        data_dir = tmp_path / "data"
        store = CryptoDataStore(data_dir)
        bars = _generate_price_data(200)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(tmp_path / "model"),
        )

        strike_pcts = [0.95, 1.05]
        expiry_days_list = [3, 7]

        # Force pandas path (bypass DuckDB)
        store._query_engine = "disabled"  # Truthy but not a real engine
        # Reset so _generate_samples picks up the store's engine
        trainer._store._query_engine = None

        # Monkey-patch to force pandas
        class _FakeStore:
            """Minimal wrapper that disables query_engine."""

            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                if name == "query_engine":
                    return None
                return getattr(self._real, name)

        real_store = trainer._store
        trainer._store = _FakeStore(real_store)
        pandas_samples = trainer._generate_samples(
            ["BTC"],
            strike_pcts,
            expiry_days_list,
        )
        trainer._store = real_store  # Restore real store (with DuckDB)

        # Force DuckDB path
        assert real_store.query_engine is not None
        duckdb_samples = trainer._generate_samples(
            ["BTC"],
            strike_pcts,
            expiry_days_list,
        )

        # Same number of samples
        assert len(pandas_samples) == len(duckdb_samples), (
            f"pandas={len(pandas_samples)}, duckdb={len(duckdb_samples)}"
        )

        # Sort both by (as_of, strike, expiry_days) for comparison
        sort_cols = ["as_of", "strike", "expiry_days"]
        pdf = pandas_samples.sort_values(sort_cols).reset_index(drop=True)
        ddf = duckdb_samples.sort_values(sort_cols).reset_index(drop=True)

        # Labels must be identical
        assert list(pdf["label"]) == list(ddf["label"])

    def test_store_query_engine_available(self, tmp_path):
        """CryptoDataStore.query_engine returns DuckDBQueryEngine when available."""
        pytest.importorskip("duckdb")

        store = CryptoDataStore(tmp_path / "data")
        engine = store.query_engine
        assert engine is not None
        assert type(engine).__name__ == "DuckDBQueryEngine"

    def test_store_query_engine_cached(self, tmp_path):
        """query_engine property returns same instance on repeated access."""
        pytest.importorskip("duckdb")

        store = CryptoDataStore(tmp_path / "data")
        engine1 = store.query_engine
        engine2 = store.query_engine
        assert engine1 is engine2


@pytest.mark.slow
class TestTrainerDenoising:
    """Tests for Savitzky-Golay denoising flag in trainer."""

    def test_denoise_flag_runs_denoiser(self, tmp_path):
        """denoise=True applies SavitzkyGolayDenoiser to training data."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            denoise=True,
            min_feature_importance=0,
        )
        # Training should complete successfully with denoising
        assert metrics["accuracy"] > 0
        assert metrics["n_train"] > 0

    def test_denoise_false_is_default(self, tmp_path):
        """Default behavior (denoise=False) does not apply denoiser."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        # Run with default (no denoise) — should work the same as before
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
        )
        assert metrics["accuracy"] > 0


@pytest.mark.slow
class TestTrainerBoruta:
    """Tests for Boruta-SHAP feature selection flag."""

    def test_boruta_flag_activates_selection(self, tmp_path):
        """use_boruta=True runs BorutaSHAPSelector instead of threshold pruning."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            use_boruta=True,
        )
        # Training should complete (either Boruta ran or fell back)
        assert metrics["accuracy"] > 0
        assert metrics["n_features"] >= 5

    def test_boruta_fallback_on_import_error(self, tmp_path):
        """If shap not installed, Boruta falls back to threshold pruning."""
        from unittest.mock import patch as _patch

        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        # Simulate ImportError for BorutaSHAPSelector
        with _patch.dict("sys.modules", {"sibyl.learning.boruta_shap": None}):
            metrics = trainer.train(
                assets=["BTC"],
                val_year=2024,
                strike_pcts=[0.95, 1.05],
                expiry_days=[7],
                use_boruta=True,
                min_feature_importance=0.005,
            )
        assert metrics["accuracy"] > 0


@pytest.mark.slow
class TestTrainerPBO:
    """Tests for CPCV PBO diagnostic flag."""

    def test_pbo_flag_computes_diagnostic(self, tmp_path):
        """compute_pbo=True adds pbo to metrics dict."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            compute_pbo=True,
            min_feature_importance=0,
        )
        assert "pbo" in metrics
        assert 0.0 <= metrics["pbo"] <= 1.0

    def test_pbo_not_computed_by_default(self, tmp_path):
        """Default behavior (compute_pbo=False) does not add pbo to metrics."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
        )
        assert "pbo" not in metrics


# ============================================================
# val_year auto-detection (risk audit fix)
# ============================================================


@pytest.mark.slow
class TestValYearAutoDetection:
    """val_year defaults to current year instead of hardcoded 2025."""

    def test_default_val_year_is_current_year(self):
        """train() without val_year uses datetime.now(UTC).year."""
        import inspect

        sig = inspect.signature(CryptoModelTrainer.train)
        # Default should be None (auto-detect at runtime)
        assert sig.parameters["val_year"].default is None

    def test_explicit_val_year_still_works(self, tmp_path):
        """Explicit val_year=2024 overrides auto-detection."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        data_dir.mkdir()
        output_dir.mkdir()

        store = CryptoDataStore(str(data_dir))

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
        )
        assert metrics["val_year"] == 2024


@pytest.mark.slow
class TestCUSUMFeatureFlag:
    """Tests for use_cusum_features trainer flag."""

    def test_cusum_features_excluded_by_default(self, tmp_path):
        """Without flag, CUSUM features should be excluded from the model."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
        )
        # Load the saved feature names
        features_file = output_dir / "features.json"
        assert features_file.exists()
        saved_features = json.loads(features_file.read_text())
        cusum_names = {
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
        }
        assert not cusum_names.intersection(saved_features), (
            "CUSUM features should be excluded when flag is off"
        )

    def test_cusum_features_included_with_flag(self, tmp_path):
        """With use_cusum_features=True, CUSUM features should be in the model."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
            use_cusum_features=True,
        )
        features_file = output_dir / "features.json"
        assert features_file.exists()
        saved_features = json.loads(features_file.read_text())
        cusum_names = {
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
        }
        assert cusum_names.issubset(set(saved_features)), (
            "CUSUM features should be included when flag is on"
        )


@pytest.mark.slow
class TestTailAugmentationFlag:
    """Tests for use_tail_augmentation trainer flag."""

    @pytest.mark.skipif(
        not _has_torch(),
        reason="torch not installed",
    )
    def test_tail_augmentation_runs(self, tmp_path):
        """With flag on and torch available, training should succeed."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
            use_tail_augmentation=True,
        )
        assert "accuracy" in metrics

    def test_tail_augmentation_off_by_default(self, tmp_path):
        """Default training should work without torch."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
        )
        # No tail_gan directory should be created
        assert not (output_dir / "tail_gan").exists()
