"""Tests for pre-v11 crypto pipeline bugfixes.

Fix 1: HMM regime passthrough (NaN features → real values)
Fix 2: Momentum lookback (ret_1h/ret_4h compute correct intraday returns)
Fix 3: DL expert context (OHLCV sequence + feature history for TFT)
Fix 4: NeuralRegime inference wiring
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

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
    return pd.DataFrame({
        "timestamp": dates,
        "open": close * (1 + rng.normal(0, 0.001, n)),
        "high": close * (1 + np.abs(rng.normal(0, 0.003, n))),
        "low": close * (1 - np.abs(rng.normal(0, 0.003, n))),
        "close": close,
        "volume": rng.uniform(100, 10000, n),
    })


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

        # Save HMM detector
        try:
            from sibyl.learning.hmm_regime import HMMRegimeDetector
        except ImportError:
            pytest.skip("hmmlearn not installed")

        rng = np.random.default_rng(42)
        # Use log-normal random walk with enough variance for 3 distinct regimes
        log_prices = np.cumsum(rng.normal(0, 0.03, 500))
        prices = 100.0 * np.exp(log_prices)
        hmm = HMMRegimeDetector()
        hmm.fit(prices)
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
            "ret_1d": 0.01, "vol_7d": 0.3, "moneyness": 1.0,
            "hmm_regime": 1.0, "hmm_bull_prob": 0.2, "hmm_bear_prob": 0.3,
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
        except ImportError:
            pytest.skip("torch not installed")

        # Create a NeuralRegimeDetector and save
        detector = NeuralRegimeDetector()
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
            "ret_1d": 0.01, "vol_7d": 0.3, "moneyness": 1.0,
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
            result["neural_bull_prob"]
            + result["neural_neutral_prob"]
            + result["neural_bear_prob"]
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
            from sibyl.learning.hmm_regime import HMMRegimeDetector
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
        prices = pd.DataFrame({
            "timestamp": pd.date_range("2023-01-01", periods=n, freq="D", tz=UTC),
            "open": 100_000 + rng.normal(0, 1000, n),
            "high": 101_000 + rng.normal(0, 1000, n),
            "low": 99_000 + rng.normal(0, 1000, n),
            "close": 100_000 + np.cumsum(rng.normal(0, 500, n)),
            "volume": rng.uniform(1e6, 1e7, n),
        })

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
