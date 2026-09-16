"""Tests for NeuralRegimeDetector and NeuralRegimeTrainer."""

from __future__ import annotations

import json

import numpy as np
import pytest

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_features(seq_len: int = 30, n_steps: int = 100) -> np.ndarray:
    """Generate synthetic (T, 3) feature array [returns, vol, log_vol]."""
    rng = np.random.default_rng(42)
    returns = rng.normal(0, 0.02, size=n_steps)
    vol = np.abs(returns).cumsum() / np.arange(1, n_steps + 1)
    log_vol = np.log1p(np.abs(returns) * 1e6)
    return np.column_stack([returns, vol, log_vol]).astype(np.float32)


def _make_training_data(
    n_steps: int = 200,
    rng_seed: int = 42,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Generate synthetic training arrays: returns, rolling_vol, log_volume, labels."""
    rng = np.random.default_rng(rng_seed)
    returns = rng.normal(0, 0.02, size=n_steps)
    rolling_vol = np.array([np.std(returns[max(0, i - 6) : i + 1]) for i in range(n_steps)])
    log_volume = np.log1p(np.abs(returns) * 1e6)
    # Structured labels: bull if return > 0.01, bear if < -0.01, else neutral
    labels = np.ones(n_steps, dtype=np.int64)  # neutral=1
    labels[returns > 0.01] = 0  # bull
    labels[returns < -0.01] = 2  # bear
    return returns, rolling_vol, log_volume, labels


# ---------------------------------------------------------------------------
# TestNeuralRegimeDetector
# ---------------------------------------------------------------------------


class TestNeuralRegimeDetector:
    """Tests for NeuralRegimeDetector forward pass, save/load, prediction."""

    def test_init_default(self) -> None:
        """Default config: n_states=3, hidden_size=32, not fitted."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        assert detector.config.n_states == 3
        assert detector.config.hidden_size == 32
        assert not detector.is_fitted

    def test_predict_output_format(self) -> None:
        """Predict returns valid regime/probs dict; probs sum to ~1.0."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        features = _make_features(seq_len=30)[-30:]  # (30, 3)
        result = detector.predict(features)

        assert "regime" in result
        assert "bull_prob" in result
        assert "neutral_prob" in result
        assert "bear_prob" in result

        regime = result["regime"]
        assert regime in (0.0, 1.0, 2.0)

        prob_sum = result["bull_prob"] + result["neutral_prob"] + result["bear_prob"]
        assert abs(prob_sum - 1.0) < 1e-5, f"Probs sum to {prob_sum}, expected ~1.0"

        # Each prob in [0, 1]
        for key in ("bull_prob", "neutral_prob", "bear_prob"):
            assert 0.0 <= result[key] <= 1.0, f"{key}={result[key]} out of [0, 1]"

    def test_predict_from_prices(self) -> None:
        """predict_from_prices works with raw price series."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        rng = np.random.default_rng(123)
        # Simulate random walk prices
        prices = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.01, size=100)))

        result = detector.predict_from_prices(prices)
        assert "regime" in result
        assert not np.isnan(result["regime"])
        prob_sum = result["bull_prob"] + result["neutral_prob"] + result["bear_prob"]
        assert abs(prob_sum - 1.0) < 1e-5

    def test_save_load_roundtrip(self, tmp_path) -> None:
        """Save -> load -> same predictions (atol=1e-5)."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        features = _make_features(seq_len=30)[-30:]

        # Get predictions before save
        result_before = detector.predict(features)

        # Save and load
        save_path = tmp_path / "neural_regime"
        detector.save(save_path)
        loaded = NeuralRegimeDetector.load(save_path)

        assert loaded.is_fitted
        assert loaded.config.hidden_size == detector.config.hidden_size

        # Predictions should match
        result_after = loaded.predict(features)
        for key in ("regime", "bull_prob", "neutral_prob", "bear_prob"):
            assert abs(result_before[key] - result_after[key]) < 1e-5, (
                f"{key}: before={result_before[key]}, after={result_after[key]}"
            )

    def test_save_creates_files(self, tmp_path) -> None:
        """save() creates config.json and neural_regime.pt."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        save_path = tmp_path / "regime_model"
        detector.save(save_path)

        assert (save_path / "config.json").exists()
        assert (save_path / "neural_regime.pt").exists()

        config = json.loads((save_path / "config.json").read_text())
        assert config["n_states"] == 3
        assert config["hidden_size"] == 32

    def test_param_count(self) -> None:
        """Parameter count should be between 5K and 50K."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        total_params = sum(p.numel() for p in detector._net.parameters())
        assert 5_000 < total_params < 50_000, f"Expected 5K-50K params, got {total_params}"

    def test_nan_input(self) -> None:
        """NaN features should produce valid output (no crash)."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        features = _make_features(seq_len=30)[-30:].copy()
        features[5, 0] = np.nan
        features[10, 1] = np.nan
        features[15, 2] = np.nan

        result = detector.predict(features)
        # Should not crash; all values should be finite
        for key in ("regime", "bull_prob", "neutral_prob", "bear_prob"):
            assert np.isfinite(result[key]), f"{key}={result[key]} is not finite"

    def test_different_configs(self) -> None:
        """Model works with various hidden_size/n_layers."""
        from sibyl.learning.neural_regime import NeuralRegimeConfig, NeuralRegimeDetector

        features = _make_features(seq_len=20)[-20:]

        for hidden, layers in [(16, 1), (32, 2), (64, 3)]:
            config = NeuralRegimeConfig(hidden_size=hidden, n_layers=layers, seq_len=20)
            detector = NeuralRegimeDetector(config=config)
            detector._fitted = True

            result = detector.predict(features)
            assert not np.isnan(result["regime"]), (
                f"NaN regime for hidden={hidden}, layers={layers}"
            )

    def test_predict_not_fitted_returns_nan(self) -> None:
        """Predict on unfitted detector returns NaN values."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        features = _make_features(seq_len=30)[-30:]
        result = detector.predict(features)

        for key in ("regime", "bull_prob", "neutral_prob", "bear_prob"):
            assert np.isnan(result[key]), f"{key} should be NaN when not fitted"

    def test_predict_from_prices_short_series(self) -> None:
        """Short price series returns NaN (not enough data for rolling vol)."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        prices = np.array([100.0, 101.0, 99.0])  # Only 3 prices
        result = detector.predict_from_prices(prices)
        for key in ("regime", "bull_prob", "neutral_prob", "bear_prob"):
            assert np.isnan(result[key])

    def test_batch_input(self) -> None:
        """3D input (batch, seq_len, 3) should work."""
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        features = _make_features(seq_len=30, n_steps=60)
        # Build (2, 30, 3) batch
        batch = np.stack([features[:30], features[30:60]])
        result = detector.predict(batch)
        assert not np.isnan(result["regime"])


# ---------------------------------------------------------------------------
# TestNeuralRegimeTrainer
# ---------------------------------------------------------------------------


class TestNeuralRegimeTrainer:
    """Tests for NeuralRegimeTrainer distillation training."""

    def test_train_returns_detector(self) -> None:
        """Training with valid data returns a fitted detector."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer

        returns, rolling_vol, log_volume, labels = _make_training_data(n_steps=200)

        trainer = NeuralRegimeTrainer()
        detector = trainer.train(
            returns=returns,
            rolling_vol=rolling_vol,
            log_volume=log_volume,
            hmm_labels=labels,
            seq_len=20,
            n_epochs=3,
            patience=2,
            hidden_size=16,
            n_layers=1,
        )

        assert detector is not None
        assert detector.is_fitted

        # Should produce valid predictions
        features = np.column_stack([returns[-20:], rolling_vol[-20:], log_volume[-20:]]).astype(
            np.float32
        )
        result = detector.predict(features)
        assert not np.isnan(result["regime"])

    def test_train_saves_model(self, tmp_path) -> None:
        """Training with output_dir saves model files."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer

        returns, rolling_vol, log_volume, labels = _make_training_data(n_steps=200)

        output_dir = tmp_path / "trained_regime"
        trainer = NeuralRegimeTrainer()
        detector = trainer.train(
            returns=returns,
            rolling_vol=rolling_vol,
            log_volume=log_volume,
            hmm_labels=labels,
            seq_len=20,
            n_epochs=3,
            patience=2,
            hidden_size=16,
            n_layers=1,
            output_dir=output_dir,
        )

        assert detector is not None
        assert (output_dir / "config.json").exists()
        assert (output_dir / "neural_regime.pt").exists()

    def test_train_too_few_samples(self) -> None:
        """With only 10 time steps, train returns None."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer

        rng = np.random.default_rng(42)
        n = 10
        returns = rng.normal(0, 0.02, size=n)
        rolling_vol = np.abs(returns)
        log_volume = np.log1p(np.abs(returns))
        labels = np.zeros(n, dtype=np.int64)

        trainer = NeuralRegimeTrainer()
        result = trainer.train(
            returns=returns,
            rolling_vol=rolling_vol,
            log_volume=log_volume,
            hmm_labels=labels,
            seq_len=30,
            n_epochs=3,
        )
        assert result is None

    def test_distillation_learnable(self) -> None:
        """Structured labels lead to a detector that predicts valid output."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer

        # Create strongly structured data
        rng = np.random.default_rng(99)
        n = 501  # divisible by 3 to avoid off-by-one
        third = n // 3

        # Generate returns with clear regimes
        returns = np.zeros(n)
        labels = np.ones(n, dtype=np.int64)

        # Bull regime (first third): positive returns
        returns[:third] = rng.normal(0.03, 0.005, size=third)
        labels[:third] = 0

        # Neutral (middle third): near-zero returns
        returns[third : 2 * third] = rng.normal(0.0, 0.005, size=third)
        labels[third : 2 * third] = 1

        # Bear (last third): negative returns
        returns[2 * third :] = rng.normal(-0.03, 0.005, size=n - 2 * third)
        labels[2 * third :] = 2

        rolling_vol = np.array([np.std(returns[max(0, i - 6) : i + 1]) for i in range(n)])
        log_volume = np.log1p(np.abs(returns) * 1e6)

        trainer = NeuralRegimeTrainer()
        detector = trainer.train(
            returns=returns,
            rolling_vol=rolling_vol,
            log_volume=log_volume,
            hmm_labels=labels,
            seq_len=20,
            n_epochs=15,
            patience=10,
            hidden_size=32,
            n_layers=2,
            lr=1e-3,
        )

        assert detector is not None
        assert detector.is_fitted

        # Verify it produces valid output on bull-like data
        bull_features = np.column_stack(
            [
                returns[:20],
                rolling_vol[:20],
                log_volume[:20],
            ]
        ).astype(np.float32)
        result = detector.predict(bull_features)
        assert not np.isnan(result["regime"])
        prob_sum = result["bull_prob"] + result["neutral_prob"] + result["bear_prob"]
        assert abs(prob_sum - 1.0) < 1e-5

    def test_build_sequences(self) -> None:
        """_build_sequences produces correct shapes."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer

        returns, rolling_vol, log_volume, labels = _make_training_data(n_steps=100)

        trainer = NeuralRegimeTrainer()
        X, y = trainer._build_sequences(returns, rolling_vol, log_volume, labels, seq_len=20)

        assert X.shape == (80, 20, 3), f"Expected (80, 20, 3), got {X.shape}"
        assert y.shape == (80,), f"Expected (80,), got {y.shape}"
        assert X.dtype == np.float32
        assert y.dtype == np.int64

    def test_build_sequences_too_short(self) -> None:
        """_build_sequences with T < seq_len returns empty arrays."""
        from sibyl.learning.neural_regime import NeuralRegimeTrainer

        trainer = NeuralRegimeTrainer()
        short = np.zeros(5)
        X, y = trainer._build_sequences(short, short, short, short.astype(np.int64), seq_len=20)

        assert X.shape[0] == 0
        assert y.shape[0] == 0


# ---------------------------------------------------------------------------
# TestRegimeLSTM (internal network)
# ---------------------------------------------------------------------------


class TestRegimeLSTM:
    """Tests for the internal _RegimeLSTM network module."""

    def test_output_shape(self) -> None:
        """Output should be (batch, n_states)."""
        from sibyl.learning.neural_regime import _RegimeLSTM

        net = _RegimeLSTM(n_states=3, hidden_size=32, n_layers=2)
        x = torch.randn(4, 30, 3)
        out = net(x)
        assert out.shape == (4, 3)

    def test_output_sums_to_one(self) -> None:
        """Softmax of logits output should sum to 1 along state dim."""
        from sibyl.learning.neural_regime import _RegimeLSTM

        net = _RegimeLSTM(n_states=3, hidden_size=16)
        x = torch.randn(8, 20, 3)
        logits = net(x)
        probs = torch.softmax(logits, dim=-1)
        row_sums = probs.sum(dim=-1)
        assert torch.allclose(row_sums, torch.ones(8), atol=1e-5)

    def test_output_range(self) -> None:
        """Softmax of logits should be in [0, 1]."""
        from sibyl.learning.neural_regime import _RegimeLSTM

        net = _RegimeLSTM(n_states=3)
        x = torch.randn(4, 30, 3)
        logits = net(x)
        probs = torch.softmax(logits, dim=-1)
        assert (probs >= 0).all() and (probs <= 1).all()


# ---------------------------------------------------------------------------
# TestNeuralRegimeConfig
# ---------------------------------------------------------------------------


class TestNeuralRegimeConfig:
    """Tests for NeuralRegimeConfig dataclass."""

    def test_to_dict_from_dict_roundtrip(self) -> None:
        from sibyl.learning.neural_regime import NeuralRegimeConfig

        config = NeuralRegimeConfig(n_states=4, hidden_size=64, n_layers=3)
        d = config.to_dict()
        restored = NeuralRegimeConfig.from_dict(d)
        assert restored.n_states == 4
        assert restored.hidden_size == 64
        assert restored.n_layers == 3

    def test_from_dict_ignores_extra_keys(self) -> None:
        from sibyl.learning.neural_regime import NeuralRegimeConfig

        d = {"n_states": 3, "hidden_size": 32, "extra_field": "ignored", "fitted": True}
        config = NeuralRegimeConfig.from_dict(d)
        assert config.n_states == 3
        assert config.hidden_size == 32


class TestNeuralRegimeTrainerIntegration:
    """Test NeuralRegime wiring in CryptoModelTrainer."""

    def test_trainer_has_use_neural_regime_param(self):
        """CryptoModelTrainer.train() accepts use_neural_regime kwarg."""
        import inspect

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        sig = inspect.signature(CryptoModelTrainer.train)
        assert "use_neural_regime" in sig.parameters


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestNeuralRegimeCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def test_save_load_records_matching_hash(self, tmp_path) -> None:
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        save_dir = tmp_path / "neural_regime"
        detector.save(save_dir)

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        import hashlib

        actual = hashlib.sha256((save_dir / "neural_regime.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = NeuralRegimeDetector.load(save_dir)
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.learning.neural_regime import NeuralRegimeConfig, NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True
        other = NeuralRegimeDetector(config=NeuralRegimeConfig())  # independent re-init
        other._fitted = True

        save_dir = tmp_path / "neural_regime"
        detector.save(save_dir)
        other_dir = tmp_path / "neural_regime_other"
        other.save(other_dir)

        # Mixed-write window: NEW (different) weights land at the final path,
        # config.json (and the hash it recorded) is still the FIRST save's.
        (save_dir / "neural_regime.pt").write_bytes((other_dir / "neural_regime.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            NeuralRegimeDetector.load(save_dir)

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path) -> None:
        from sibyl.learning.neural_regime import NeuralRegimeDetector

        detector = NeuralRegimeDetector()
        detector._fitted = True

        save_dir = tmp_path / "neural_regime"
        detector.save(save_dir)

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = NeuralRegimeDetector.load(save_dir)
        assert loaded.is_fitted
