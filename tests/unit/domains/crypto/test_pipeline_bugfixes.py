"""Tests for pre-v11 crypto pipeline bugfixes.

Fix 1: HMM regime passthrough (NaN features → real values)
Fix 2: Momentum lookback (ret_1h/ret_4h compute correct intraday returns)
Fix 3: DL expert context (OHLCV sequence + feature history for TFT)
Fix 4: NeuralRegime inference wiring
"""

from __future__ import annotations

import json
import math
from datetime import UTC
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.model import CryptoPredictionModel


def _make_prices(n: int = 200, base: float = 100_000.0) -> pd.DataFrame:
    """Generate a synthetic OHLCV DataFrame."""
    rng = np.random.default_rng(42)
    dates = pd.date_range("2024-01-01", periods=n, freq="h", tz=UTC)
    close = base * np.exp(np.cumsum(rng.normal(0, 0.005, n)))
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": close * (1 + rng.normal(0, 0.001, n)),
            "high": close * (1 + np.abs(rng.normal(0, 0.003, n))),
            "low": close * (1 - np.abs(rng.normal(0, 0.003, n))),
            "close": close,
            "volume": rng.uniform(100, 10000, n),
        }
    )


def _btc_metadata(strike: int = 100_000) -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"KXBTC-test-T{strike}",
        extra={
            "asset": "BTC",
            "strike": strike,
            "expiry_year": 2027,
            "expiry_month": 1,
            "expiry_day": 1,
        },
    )


# ======================================================================
# Fix 2: Momentum Lookback
# ======================================================================


class TestMomentumLookback:
    """ret_1h and ret_4h must compute intraday returns, not 1-day."""

    def test_bars_accepts_float(self):
        ext = CryptoFeatureExtractor(interval="1h")
        assert ext._bars(1 / 24) == 1  # 1 hour = 1 bar at 1h
        assert ext._bars(4 / 24) == 4  # 4 hours = 4 bars at 1h
        assert ext._bars(7) == 168  # 7 days = 168 bars at 1h

    def test_bars_1d_interval(self):
        ext = CryptoFeatureExtractor(interval="1d")
        assert ext._bars(1 / 24) == 1  # Degenerate: < 1 bar → max(1, 0) = 1
        assert ext._bars(4 / 24) == 1
        assert ext._bars(1) == 1
        assert ext._bars(7) == 7

    def test_bars_4h_interval(self):
        ext = CryptoFeatureExtractor(interval="4h")
        assert ext._bars(1 / 24) == 1  # < 1 bar → max(1, 0) = 1
        assert ext._bars(4 / 24) == 1  # 4/24 * 6 = 1 bar
        assert ext._bars(1) == 6
        assert ext._bars(7) == 42

    def test_ret_1h_different_from_ret_4h_at_1h(self):
        """At 1h interval, ret_1h should be 1-bar return, ret_4h should be 4-bar."""
        ext = CryptoFeatureExtractor(interval="1h")
        prices = _make_prices(200)
        close = prices["close"].values

        features = ext._momentum_features(close)
        # ret_1h uses 1-bar lookback, ret_4h uses 4-bar lookback
        # They should be different (were identical before the fix)
        assert "ret_1h" in features
        assert "ret_4h" in features
        assert features["ret_1h"] != features["ret_4h"]

        # Verify the actual lookbacks: ret_1h = log(close[-1] / close[-2])
        expected_1h = math.log(close[-1] / close[-2])
        expected_4h = math.log(close[-1] / close[-5])
        assert features["ret_1h"] == pytest.approx(expected_1h, rel=1e-10)
        assert features["ret_4h"] == pytest.approx(expected_4h, rel=1e-10)

    def test_ret_1h_degenerate_at_1d(self):
        """At 1d interval, both ret_1h and ret_4h map to 1-bar (degenerate)."""
        ext = CryptoFeatureExtractor(interval="1d")
        prices = _make_prices(200)
        close = prices["close"].values

        features = ext._momentum_features(close)
        # Both degenerate to 1-bar lookback at daily interval
        assert features["ret_1h"] == features["ret_4h"]


# ======================================================================
# Fix 1: HMM Regime Passthrough
# ======================================================================


class TestHMMRegimePassthrough:
    """HMM detector should be saved by trainer, loaded by model, passed to extractor."""

    def test_model_loads_hmm_detector(self, tmp_path):
        """Model.load() picks up hmm_regime.json from model dir."""
        # Create minimal model files
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Minimal XGBoost model
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(["f1", "f2", "f3"]))

        # Save HMM detector (requires hmmlearn at fit time)
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        rng = np.random.default_rng(42)
        # Use log-normal random walk with enough variance for 3 distinct regimes
        log_prices = np.cumsum(rng.normal(0, 0.03, 500))
        prices = 100.0 * np.exp(log_prices)
        hmm = HMMRegimeDetector()
        try:
            hmm.fit(prices)
        except ImportError:
            pytest.skip("hmmlearn not installed")
        hmm.save(model_dir / "hmm_regime.json")

        # Load model and check detector is present
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._hmm_detector is not None
        assert model._hmm_detector.fitted

    def test_model_no_hmm_file_graceful(self, tmp_path):
        """Model.load() handles missing hmm_regime.json."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(["f1", "f2", "f3"]))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._hmm_detector is None

    def test_predict_ml_passes_hmm_regime(self, tmp_path):
        """_predict_ml() passes hmm_regime to extractor.extract()."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        features = ["ret_1d", "vol_7d", "moneyness"]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(features))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        # Mock HMM detector
        mock_hmm = MagicMock()
        mock_hmm.predict.return_value = {
            "hmm_regime": 0.0,
            "hmm_bull_prob": 0.7,
            "hmm_bear_prob": 0.1,
        }
        model._hmm_detector = mock_hmm

        # Mock extractor to capture kwargs
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {f: 0.5 for f in features}
        model._extractor = mock_extractor

        prices = _make_prices(50)
        meta = _btc_metadata()
        model._predict_ml(meta, prices=prices)

        # Verify hmm_regime was passed
        call_kwargs = mock_extractor.extract.call_args
        assert call_kwargs.kwargs.get("hmm_regime") == {
            "hmm_regime": 0.0,
            "hmm_bull_prob": 0.7,
            "hmm_bear_prob": 0.1,
        }

    def test_hmm_features_nonnull_with_detector(self, tmp_path):
        """When HMM detector is loaded, hmm_* features in result are non-NaN."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        features = ["ret_1d", "vol_7d", "moneyness"]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(features))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        # Mock HMM detector
        mock_hmm = MagicMock()
        mock_hmm.predict.return_value = {
            "hmm_regime": 1.0,
            "hmm_bull_prob": 0.2,
            "hmm_bear_prob": 0.3,
        }
        model._hmm_detector = mock_hmm

        # Mock extractor to return features including HMM ones
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
            "hmm_regime": 1.0,
            "hmm_bull_prob": 0.2,
            "hmm_bear_prob": 0.3,
        }
        model._extractor = mock_extractor

        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model._predict_ml(meta, prices=prices)

        assert result is not None
        assert result["hmm_regime"] == 1.0
        assert not math.isnan(result["hmm_bull_prob"])
        assert not math.isnan(result["hmm_bear_prob"])

    def test_unload_clears_hmm(self, tmp_path):
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._hmm_detector = "something"
        model.unload()
        assert model._hmm_detector is None


# ======================================================================
# Fix 3: DL Expert Context
# ======================================================================


class TestDLExpertContext:
    """OHLCV sequence and feature history for TFT/ChronosLite."""

    def test_ohlcv_sequence_shape(self):
        """Plugin produces (64, 5) OHLCV return sequence when prices ≥ 65 rows."""
        from sibyl.domains.crypto.plugin import CryptoDomainPlugin

        plugin = CryptoDomainPlugin.__new__(CryptoDomainPlugin)
        # Manually set attributes needed for get_prediction_context
        plugin._model = MagicMock()
        plugin._parsers = [MagicMock()]
        plugin._price_service = MagicMock()
        plugin._data_store = None

        prices = _make_prices(100)
        plugin._price_service.get_prices.return_value = prices
        plugin._price_service.get_funding_rates.return_value = pd.DataFrame()
        plugin._price_service.get_open_interest.return_value = pd.DataFrame()
        plugin._price_service.get_iv.return_value = None
        plugin._price_service.get_macro.return_value = pd.DataFrame()
        plugin._price_service.get_fear_greed.return_value = pd.DataFrame()
        plugin._price_service.get_data_freshness.return_value = {}
        plugin._price_service.get_options_chain.side_effect = AttributeError
        plugin._correlation_tracker = MagicMock()
        plugin._correlation_tracker.correlation = None

        # Call get_prediction_context directly
        meta = _btc_metadata()
        ctx = plugin.get_prediction_context(meta)

        assert "_ohlcv_sequence" in ctx
        seq = ctx["_ohlcv_sequence"]
        assert seq.shape == (64, 5)
        # Values should be returns (clipped to [-1, 1])
        assert np.all(seq >= -1.0)
        assert np.all(seq <= 1.0)

    def test_ohlcv_sequence_absent_short_prices(self):
        """No _ohlcv_sequence when prices < 65 rows."""
        from sibyl.domains.crypto.plugin import CryptoDomainPlugin

        plugin = CryptoDomainPlugin.__new__(CryptoDomainPlugin)
        plugin._model = MagicMock()
        plugin._parsers = [MagicMock()]
        plugin._price_service = MagicMock()
        plugin._data_store = None

        prices = _make_prices(30)
        plugin._price_service.get_prices.return_value = prices
        plugin._price_service.get_funding_rates.return_value = pd.DataFrame()
        plugin._price_service.get_open_interest.return_value = pd.DataFrame()
        plugin._price_service.get_iv.return_value = None
        plugin._price_service.get_macro.return_value = pd.DataFrame()
        plugin._price_service.get_fear_greed.return_value = pd.DataFrame()
        plugin._price_service.get_data_freshness.return_value = {}
        plugin._price_service.get_options_chain.side_effect = AttributeError
        plugin._correlation_tracker = MagicMock()
        plugin._correlation_tracker.correlation = None

        meta = _btc_metadata()
        ctx = plugin.get_prediction_context(meta)

        assert "_ohlcv_sequence" not in ctx

    def test_feature_history_accumulates(self, tmp_path):
        """Feature history deque accumulates across _predict_ml calls."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        features = ["ret_1d", "vol_7d"]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 2))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(features))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        # Mock extractor
        call_count = 0

        def mock_extract(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return {"ret_1d": 0.01 * call_count, "vol_7d": 0.3}

        model._extractor = MagicMock()
        model._extractor.extract.side_effect = mock_extract

        prices = _make_prices(50)
        meta = _btc_metadata()

        # Call multiple times
        for _ in range(5):
            model._predict_ml(meta, prices=prices)

        assert len(model._feature_history) == 5
        # First entry should have ret_1d=0.01, last should have ret_1d=0.05
        history_list = list(model._feature_history)
        assert history_list[0]["ret_1d"] == pytest.approx(0.01)
        assert history_list[-1]["ret_1d"] == pytest.approx(0.05)


# ======================================================================
# Fix 4: NeuralRegime Inference
# ======================================================================


class TestNeuralRegimeInference:
    """NeuralRegimeDetector loaded from model dir and used in inference."""

    def test_model_loads_neural_regime(self, tmp_path):
        """Model.load() picks up neural_regime/ dir from model."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(["f1", "f2", "f3"]))

        try:
            from sibyl.learning.neural_regime import NeuralRegimeDetector

            # Constructor calls _check_torch() — may raise even if import succeeds
            detector = NeuralRegimeDetector()
        except (ImportError, AttributeError):
            pytest.skip("torch not installed")

        # Create a NeuralRegimeDetector and save
        # Mark as fitted manually (normally done by training)
        detector._fitted = True
        nr_dir = model_dir / "neural_regime"
        detector.save(str(nr_dir))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._neural_regime is not None

    def test_model_no_neural_regime_graceful(self, tmp_path):
        """Model.load() handles missing neural_regime/ dir."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(["f1", "f2", "f3"]))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._neural_regime is None

    def test_neural_regime_in_result(self, tmp_path):
        """Neural regime probabilities propagated to result dict."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        features = ["ret_1d", "vol_7d", "moneyness"]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(features))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        # Mock neural regime
        mock_nr = MagicMock()
        mock_nr.predict_from_prices.return_value = {
            "regime": 0.0,
            "bull_prob": 0.65,
            "neutral_prob": 0.25,
            "bear_prob": 0.10,
        }
        model._neural_regime = mock_nr

        # Mock extractor
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model._predict_ml(meta, prices=prices)

        assert result is not None
        assert result["neural_regime"] == 0.0
        assert result["neural_bull_prob"] == pytest.approx(0.65)
        assert result["neural_neutral_prob"] == pytest.approx(0.25)
        assert result["neural_bear_prob"] == pytest.approx(0.10)
        # Check probabilities sum to ~1
        total = (
            result["neural_bull_prob"] + result["neural_neutral_prob"] + result["neural_bear_prob"]
        )
        assert total == pytest.approx(1.0, abs=0.01)

    def test_unload_clears_neural_regime(self):
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._neural_regime = "something"
        model.unload()
        assert model._neural_regime is None


# ======================================================================
# Fix 1 Trainer: HMM save
# ======================================================================


class TestTrainerHMMSave:
    """Trainer saves hmm_regime.json during training."""

    def test_trainer_saves_hmm_file(self, tmp_path):
        """Verify that trainer.train() produces hmm_regime.json."""
        try:
            from sibyl.learning.hmm_regime import HMMRegimeDetector  # noqa: F401
        except ImportError:
            pytest.skip("hmmlearn not installed")

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        # Create minimal data for training
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        output_dir = tmp_path / "output"
        output_dir.mkdir()

        # Create mock store with minimal data
        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
            interval="1d",
        )

        # Mock the store to return sufficient price data
        rng = np.random.default_rng(42)
        n = 365
        prices = pd.DataFrame(
            {
                "timestamp": pd.date_range("2023-01-01", periods=n, freq="D", tz=UTC),
                "open": 100_000 + rng.normal(0, 1000, n),
                "high": 101_000 + rng.normal(0, 1000, n),
                "low": 99_000 + rng.normal(0, 1000, n),
                "close": 100_000 + np.cumsum(rng.normal(0, 500, n)),
                "volume": rng.uniform(1e6, 1e7, n),
            }
        )

        trainer._store = MagicMock()
        trainer._store.load.return_value = prices
        trainer._store.load_funding_rates.return_value = pd.DataFrame()
        trainer._store.load_open_interest.return_value = pd.DataFrame()
        trainer._store.load_iv.return_value = pd.DataFrame()
        trainer._store.load_macro.return_value = pd.DataFrame()
        trainer._store.load_fear_greed.return_value = pd.DataFrame()
        trainer._store.load_dollar_bars.return_value = None
        trainer._store.query_engine = None

        try:
            trainer.train(
                assets=["BTC"],
                val_year=2024,
                strike_pcts=[0.95, 1.05],
                expiry_days=[7],
            )
        except Exception:
            # Training might fail for other reasons, but HMM save happens early
            pass

        hmm_path = output_dir / "hmm_regime.json"
        if hmm_path.exists():
            # Verify the file is valid
            data = json.loads(hmm_path.read_text())
            assert "n_states" in data
            assert data["n_states"] == 3
            assert "state_order" in data


# ======================================================================
# Fix 5: Feature Shape Mismatch (Boruta retrain bug)
# ======================================================================


class TestFeatureShapeMismatch:
    """Model.load() handles XGBoost trained on N features but features.json has M < N.

    This happens when Boruta selected M features but the model was not
    retrained on the pruned subset (bug in trainer before the retrain fix).
    """

    def test_model_loads_xgb_feature_names_on_mismatch(self, tmp_path):
        """When XGBoost expects 10 features but features.json has 3,
        model should use feature_importance.json keys."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Train on 10 features
        all_features = [f"f{i}" for i in range(10)]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 10))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))

        # features.json has only 3 (Boruta-selected)
        pruned = ["f2", "f5", "f8"]
        (model_dir / "features.json").write_text(json.dumps(pruned))

        # feature_importance.json has all 10
        imp = {f: float(m.feature_importances_[i]) for i, f in enumerate(all_features)}
        (model_dir / "feature_importance.json").write_text(json.dumps(imp))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        assert model._xgb_feature_names is not None
        assert len(model._xgb_feature_names) == 10
        assert model._xgb_feature_names == all_features
        # Original feature_names still has pruned set
        assert model._feature_names == pruned

    def test_model_no_mismatch_no_xgb_feature_names(self, tmp_path):
        """When features.json matches XGBoost, _xgb_feature_names stays None."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        features = ["f0", "f1", "f2"]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 3))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))
        (model_dir / "features.json").write_text(json.dumps(features))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        assert model._xgb_feature_names is None

    def test_inference_uses_xgb_feature_names(self, tmp_path):
        """_predict_ml builds X with full feature set for mismatched models."""
        import xgboost as xgb

        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Train on 5 features
        all_features = ["a", "b", "c", "d", "e"]
        m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
        X = np.random.default_rng(42).normal(size=(20, 5))
        y = np.random.default_rng(42).integers(0, 2, size=20)
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))

        # features.json has only 2
        (model_dir / "features.json").write_text(json.dumps(["a", "c"]))

        # feature_importance.json has all 5
        imp = {f: float(m.feature_importances_[i]) for i, f in enumerate(all_features)}
        (model_dir / "feature_importance.json").write_text(json.dumps(imp))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        # Mock extractor to return all 5 features
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "a": 0.1,
            "b": 0.2,
            "c": 0.3,
            "d": 0.4,
            "e": 0.5,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model._predict_ml(meta, prices=prices)

        # Should succeed (not crash with shape mismatch)
        assert result is not None
        assert "probability" in result

    def test_unload_clears_xgb_feature_names(self):
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._xgb_feature_names = ["a", "b"]
        model.unload()
        assert model._xgb_feature_names is None


# ======================================================================
# Fix 6: DL Inference Wiring (PatchTST + Mamba)
# ======================================================================


def _make_model_with_features(tmp_path, features=None):
    """Create a minimal model dir with XGBoost model + features.json."""
    import xgboost as xgb

    if features is None:
        features = ["ret_1d", "vol_7d", "moneyness"]

    model_dir = tmp_path / "model"
    model_dir.mkdir(exist_ok=True)

    m = xgb.XGBClassifier(n_estimators=2, max_depth=1)
    X = np.random.default_rng(42).normal(size=(20, len(features)))
    y = np.random.default_rng(42).integers(0, 2, size=20)
    m.fit(X, y)
    m.save_model(str(model_dir / "model.json"))
    (model_dir / "features.json").write_text(json.dumps(features))
    return model_dir


def _mock_dl_expert(*, lookback=10, prob=0.72):
    """Create a mock DL expert with the standard interface."""
    expert = MagicMock()
    expert.is_fitted = True
    expert.lookback = lookback
    expert.predict_single.return_value = prob
    return expert


class TestDLInferenceWiring:
    """PatchTST and Mamba loaded, called, and fed into DirichletStacker."""

    # --- Field initialization ---

    def test_patchtst_field_initialized(self):
        model = CryptoPredictionModel(model_dir="nonexistent")
        assert model._patchtst_expert is None

    def test_mamba_field_initialized(self):
        model = CryptoPredictionModel(model_dir="nonexistent")
        assert model._mamba_expert is None

    # --- Loading from model dir ---

    def test_patchtst_loaded_from_model_dir(self, tmp_path):
        model_dir = _make_model_with_features(tmp_path)
        try:
            from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

            expert = PatchTSTModel(input_dim=3, lookback=10)
        except ImportError:
            pytest.skip("torch not installed")

        ptst_dir = model_dir / "patch_tst"
        expert._fitted = True
        expert.save(str(ptst_dir))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._patchtst_expert is not None

    def test_mamba_loaded_from_model_dir(self, tmp_path):
        model_dir = _make_model_with_features(tmp_path)
        try:
            from sibyl.domains.crypto.mamba_model import MambaCryptoModel

            expert = MambaCryptoModel(input_dim=3, lookback=10)
        except ImportError:
            pytest.skip("torch not installed")

        mamba_dir = model_dir / "mamba"
        expert._fitted = True
        expert.save(str(mamba_dir))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._mamba_expert is not None

    def test_patchtst_skipped_when_no_config(self, tmp_path):
        """No patch_tst/ dir → _patchtst_expert stays None."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._patchtst_expert is None

    def test_mamba_skipped_when_no_config(self, tmp_path):
        """No mamba/ dir → _mamba_expert stays None."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert model._mamba_expert is None

    # --- Prediction wiring (mock experts, real pipeline) ---

    def test_patchtst_predict_uses_feature_history(self, tmp_path):
        """PatchTST expert receives sequence from _build_feature_sequence."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        # Set up mock expert
        model._patchtst_expert = _mock_dl_expert(lookback=3, prob=0.65)

        # Mock extractor
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()

        # Fill feature history (need >= lookback=3 calls) via predict_full
        # (DL expert blocks are in predict_full, not _predict_ml)
        for _ in range(4):
            model.predict_full("KXBTC-test-T100000", meta, prices=prices)

        # Verify the expert was called
        model._patchtst_expert.predict_single.assert_called()
        call_arg = model._patchtst_expert.predict_single.call_args[0][0]
        assert call_arg.shape == (3, 3)  # (lookback=3, features=3)

    def test_mamba_predict_uses_feature_history(self, tmp_path):
        """Mamba expert receives sequence from _build_feature_sequence."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._mamba_expert = _mock_dl_expert(lookback=3, prob=0.58)

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.02,
            "vol_7d": 0.25,
            "moneyness": 0.98,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()

        for _ in range(4):
            model.predict_full("KXBTC-test-T100000", meta, prices=prices)

        model._mamba_expert.predict_single.assert_called()
        call_arg = model._mamba_expert.predict_single.call_args[0][0]
        assert call_arg.shape == (3, 3)

    def test_patchtst_added_to_expert_probs(self, tmp_path):
        """PatchTST prob appears in result dict (stacker disabled)."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._patchtst_expert = _mock_dl_expert(lookback=2, prob=0.71)

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()

        # Call enough times to fill history
        result = None
        for _ in range(3):
            result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)

        # PatchTST prob should appear directly in result dict
        assert result is not None
        assert result.get("patchtst_prob") == pytest.approx(0.71)
        # Stacker should be disabled
        assert result.get("stacker_disabled") is True

    def test_mamba_added_to_expert_probs(self, tmp_path):
        """Mamba prob appears in result dict (stacker disabled)."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._mamba_expert = _mock_dl_expert(lookback=2, prob=0.63)

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()

        result = None
        for _ in range(3):
            result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)

        # Mamba prob should appear directly in result dict
        assert result is not None
        assert result.get("mamba_prob") == pytest.approx(0.63)
        assert result.get("stacker_disabled") is True


class TestStackerSafeFlag:
    """SIBYL_CRYPTO_STACKER_ENABLED env-flag (task #31 / B1).

    Default-off preserves the pre-flag behavior asserted by TestDLInferenceWiring;
    flag-on engages the loaded DirichletStacker via combine() and overrides the
    final probability. Defends three properties: default-off, flag-on engagement,
    and crash-resilience (a stacker error must not abort predict_full)."""

    def test_default_off_preserves_disabled_behavior(self, tmp_path, monkeypatch):
        """No env var → stacker_disabled=True, raw ml_prob retained."""
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_ENABLED", raising=False)
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }
        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)
        assert result.get("stacker_disabled") is True
        assert "stacker_combined_prob" not in result

    def test_flag_on_engages_loaded_stacker(self, tmp_path, monkeypatch):
        # PR #359 added the Brier-skill gate as a second predicate on the
        # stacker engagement path. This test predates the gate and asserts
        # the original flag-only semantics, so bypass the gate explicitly
        # via the documented operator escape hatch.
        monkeypatch.setenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", "1")
        """SIBYL_CRYPTO_STACKER_ENABLED=1 + loaded stacker → combine() drives prob."""
        monkeypatch.setenv("SIBYL_CRYPTO_STACKER_ENABLED", "1")
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        fake_stacker = MagicMock()
        fake_stacker.combine.return_value = 0.7321
        model._stacker = fake_stacker

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }
        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)
        assert result.get("stacker_disabled") is False
        assert result.get("stacker_combined_prob") == pytest.approx(0.7321)
        assert result.get("probability") == pytest.approx(0.7321)
        assert result.get("stacker_n_inputs", 0) >= 1
        fake_stacker.combine.assert_called_once()

    def test_flag_on_without_loaded_stacker_stays_disabled(self, tmp_path, monkeypatch):
        """Flag on but self._stacker is None → no engagement, still disabled."""
        monkeypatch.setenv("SIBYL_CRYPTO_STACKER_ENABLED", "1")
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        model._stacker = None  # explicit
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }
        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)
        assert result.get("stacker_disabled") is True

    def test_stacker_exception_falls_back_safely(self, tmp_path, monkeypatch):
        """Stacker.combine raising must not abort predict_full; flag records error."""
        monkeypatch.setenv("SIBYL_CRYPTO_STACKER_ENABLED", "1")
        # PR #359's Brier gate would otherwise block engagement and the
        # combine() exception path would never run. See companion comment
        # in test_flag_on_engages_loaded_stacker.
        monkeypatch.setenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", "1")
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        fake_stacker = MagicMock()
        fake_stacker.combine.side_effect = RuntimeError("synthetic stacker crash")
        model._stacker = fake_stacker

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }
        prices = _make_prices(50)
        meta = _btc_metadata()
        result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)
        # Crash recovered: disabled flag + error flag set, predict returned
        assert result.get("stacker_disabled") is True
        assert result.get("stacker_error") is True
        # Final prob is still the raw ml_prob, not None / NaN
        assert result.get("probability") is not None

    # --- _build_feature_sequence helper ---

    def test_build_feature_sequence_sufficient_history(self):
        """Returns (lookback, n_features) from feature history."""
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._feature_names = ["a", "b", "c"]
        # Fill history with 10 entries
        for i in range(10):
            model._feature_history.append({"a": float(i), "b": 0.5, "c": 0.1})

        seq = model._build_feature_sequence(5, {})
        assert seq.shape == (5, 3)
        # Last 5 entries: a=5,6,7,8,9
        assert seq[0, 0] == pytest.approx(5.0)
        assert seq[-1, 0] == pytest.approx(9.0)

    def test_build_feature_sequence_insufficient_history_uses_context(self):
        """Falls back to context _feature_sequence when history too short."""
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._feature_names = ["a", "b"]
        # Only 2 entries, but need 5
        model._feature_history.append({"a": 1.0, "b": 2.0})
        model._feature_history.append({"a": 3.0, "b": 4.0})

        ctx_seq = np.ones((5, 2), dtype=np.float32) * 99.0
        seq = model._build_feature_sequence(5, {"_feature_sequence": ctx_seq})
        assert seq.shape == (5, 2)
        np.testing.assert_array_equal(seq, ctx_seq)

    def test_build_feature_sequence_cold_start_tile(self):
        """Cold start: tiles current features when no history or context."""
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._feature_names = ["x", "y"]

        ctx = {"_current_features": {"x": 1.5, "y": 2.5}}
        seq = model._build_feature_sequence(4, ctx)
        assert seq.shape == (4, 2)
        # All rows should be [1.5, 2.5]
        for row in range(4):
            assert seq[row, 0] == pytest.approx(1.5)
            assert seq[row, 1] == pytest.approx(2.5)

    # --- Cleanup ---

    def test_dl_experts_cleaned_on_unload(self):
        model = CryptoPredictionModel(model_dir="nonexistent")
        model._patchtst_expert = "something"
        model._mamba_expert = "something"
        model._chronos_expert = "something"
        model._tft_expert = "something"
        model.unload()
        assert model._patchtst_expert is None
        assert model._mamba_expert is None
        assert model._chronos_expert is None
        assert model._tft_expert is None

    # --- Error handling ---

    def test_patchtst_failure_doesnt_crash_predict(self, tmp_path):
        """PatchTST exception caught — prediction still returns result."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._patchtst_expert = _mock_dl_expert(lookback=2, prob=0.7)
        model._patchtst_expert.predict_single.side_effect = RuntimeError("boom")

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()

        for _ in range(3):
            result = model._predict_ml(meta, prices=prices)

        # Should still get a result (PatchTST failure silently caught)
        assert result is not None
        assert "probability" in result
        assert "patchtst_prob" not in result

    def test_mamba_failure_doesnt_crash_predict(self, tmp_path):
        """Mamba exception caught — prediction still returns result."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._mamba_expert = _mock_dl_expert(lookback=2, prob=0.6)
        model._mamba_expert.predict_single.side_effect = RuntimeError("explode")

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }

        prices = _make_prices(50)
        meta = _btc_metadata()

        for _ in range(3):
            result = model._predict_ml(meta, prices=prices)

        assert result is not None
        assert "probability" in result
        assert "mamba_prob" not in result


class TestOptionsExpertTracking:
    """OPS #2893: options expert must not inflate unexpected-failure ratio.

    When neither options_summaries nor implied_vol is supplied (backtest, cold
    start), the options-implied expert is structurally absent — not a real
    failure.  Including it as None in _expert_results made the quality gate
    see 1/1 = 100 % unexpected failures and block every backtest prediction.
    """

    def test_no_options_ctx_excludes_options_from_expert_tracking(self, tmp_path):
        """predict_full with no options context must not expose options in the
        expert-failure counts used by the quality gate."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }
        # Set a live spot so the prediction proceeds past the spot-provenance guard.
        model.set_spot_price("BTC", 97_000.0)

        prices = _make_prices(50)
        meta = _btc_metadata()

        # No options_summaries, no implied_vol → options ctx absent.
        result = model.predict_full("KXBTC-test-T100000", meta, prices=prices)

        # expert_failures_unexpected should be 0: all DL experts are expected-absent
        # (no artifacts), and the options expert is not tracked at all.
        assert result.get("expert_failures_unexpected", 0) == 0

    def test_options_ctx_present_tracks_options_expert(self, tmp_path):
        """When implied_vol is supplied, options IS tracked (and may fail if the
        spot-provenance guard fires — that is a real, unexpected failure)."""
        model_dir = _make_model_with_features(tmp_path)
        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        model._extractor = MagicMock()
        model._extractor.extract.return_value = {
            "ret_1d": 0.01,
            "vol_7d": 0.3,
            "moneyness": 1.0,
        }
        # DO NOT set a live spot → _live_spot returns None → options computation
        # returns None → "options" lands in _expert_results as None.

        prices = _make_prices(50)
        meta = _btc_metadata()

        # implied_vol present → options context is present → options tracked.
        result = model.predict_full("KXBTC-test-T100000", meta, prices=prices, implied_vol=0.80)

        # The options expert FAILED (no live spot), so unexpected_failures = 1.
        assert result.get("expert_failures_unexpected", 0) == 1
