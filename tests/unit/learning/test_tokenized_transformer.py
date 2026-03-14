"""Tests for TokenizedTransformerPipeline -- calibrated tokenized prediction."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from sibyl.learning.tokenized_transformer import (
    TokenizedTransformerConfig,
    TokenizedTransformerPipeline,
    TokenizedTransformerResult,
    _logit,
    _sigmoid,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_data(
    n: int = 100, d: int = 5, seed: int = 42
) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    X = rng.standard_normal((n, d))
    y = (X[:, 0] > 0).astype(np.float64)
    return X, y


def _make_mock_model(n_samples: int, logit_value: float = 0.5):
    """Return a mock torch model that returns constant logits."""
    mock = MagicMock()
    mock.train = MagicMock()
    mock.eval = MagicMock()
    mock.parameters = MagicMock(return_value=[])

    # squeeze(-1) returns array; numpy() returns ndarray
    result_tensor = MagicMock()
    squeezed = MagicMock()
    squeezed.numpy = MagicMock(
        return_value=np.full(n_samples, logit_value, dtype=np.float32)
    )
    # For backward compat
    squeezed.backward = MagicMock()
    squeezed.item = MagicMock(return_value=float(logit_value))
    result_tensor.squeeze = MagicMock(return_value=squeezed)
    mock.return_value = result_tensor
    return mock


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self) -> None:
        cfg = TokenizedTransformerConfig()
        assert cfg.vocab_size == 256
        assert cfg.tokenizer_method == "quantile"
        assert cfg.calibration_method == "temperature"
        assert cfg.sequence_length == 64
        assert cfg.d_model == 64
        assert cfg.n_heads == 4
        assert cfg.n_layers == 2
        assert cfg.temperature == 1.0

    def test_custom_values(self) -> None:
        cfg = TokenizedTransformerConfig(
            vocab_size=128,
            tokenizer_method="kmeans",
            calibration_method="platt",
            sequence_length=32,
            d_model=32,
            n_heads=2,
            n_layers=1,
            temperature=2.0,
        )
        assert cfg.vocab_size == 128
        assert cfg.tokenizer_method == "kmeans"
        assert cfg.calibration_method == "platt"
        assert cfg.d_model == 32
        assert cfg.temperature == 2.0

    def test_frozen(self) -> None:
        cfg = TokenizedTransformerConfig()
        with pytest.raises(AttributeError):
            cfg.vocab_size = 64  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestResult
# ---------------------------------------------------------------------------


class TestResult:
    def test_defaults(self) -> None:
        r = TokenizedTransformerResult()
        assert r.raw_prob == 0.0
        assert r.calibrated_prob == 0.0
        assert r.token_sequence == []
        assert r.calibration_temperature == 1.0
        assert r.n_tokens == 0

    def test_mutable(self) -> None:
        r = TokenizedTransformerResult(raw_prob=0.7)
        r.raw_prob = 0.8
        assert r.raw_prob == 0.8

    def test_custom_values(self) -> None:
        r = TokenizedTransformerResult(
            raw_prob=0.6,
            calibrated_prob=0.55,
            token_sequence=[1, 2, 3],
            calibration_temperature=1.5,
            n_tokens=3,
        )
        assert r.raw_prob == 0.6
        assert r.token_sequence == [1, 2, 3]
        assert r.n_tokens == 3


# ---------------------------------------------------------------------------
# TestInit
# ---------------------------------------------------------------------------


class TestInit:
    def test_init_with_mock_torch(self) -> None:
        pipe = TokenizedTransformerPipeline()
        assert pipe.config.vocab_size == 256
        assert not pipe._fitted
        assert pipe._model is None
        assert pipe._boundaries is None

    def test_init_custom_config(self) -> None:
        cfg = TokenizedTransformerConfig(vocab_size=64, d_model=32)
        pipe = TokenizedTransformerPipeline(cfg)
        assert pipe.config.vocab_size == 64
        assert pipe.config.d_model == 32

    def test_init_without_torch(self) -> None:
        """Pipeline can be instantiated without torch."""
        with patch.dict("sys.modules", {"torch": None}):
            # Re-import to pick up missing torch
            pipe = TokenizedTransformerPipeline()
            assert not pipe._fitted


# ---------------------------------------------------------------------------
# TestFitTokenizer
# ---------------------------------------------------------------------------


class TestFitTokenizer:
    def test_quantile_binning_shape(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=16)
        )
        X, _ = _make_data(100, d=3)
        pipe._fit_tokenizer(X)
        assert pipe._tokenizer_fitted
        assert pipe._boundaries is not None
        assert pipe._boundaries.shape == (3, 17)  # n_features x (vocab+1)

    def test_quantile_monotonic(self) -> None:
        """Boundaries should be monotonically non-decreasing."""
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=8)
        )
        X, _ = _make_data(200, d=2)
        pipe._fit_tokenizer(X)
        assert pipe._boundaries is not None
        for col in range(2):
            diffs = np.diff(pipe._boundaries[col])
            assert np.all(diffs >= 0)

    def test_fit_single_feature(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=4)
        )
        X = np.array([[1.0], [2.0], [3.0], [4.0], [5.0]])
        pipe._fit_tokenizer(X)
        assert pipe._boundaries is not None
        assert pipe._boundaries.shape[0] == 1


# ---------------------------------------------------------------------------
# TestTokenize
# ---------------------------------------------------------------------------


class TestTokenize:
    def test_correct_token_range(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=16)
        )
        X, _ = _make_data(50, d=4)
        pipe._fit_tokenizer(X)
        tokens = pipe._tokenize(X)
        assert tokens.shape == (50, 4)
        assert tokens.min() >= 0
        assert tokens.max() < 16

    def test_edge_values(self) -> None:
        """Extreme values should be clamped to first/last bin."""
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=8)
        )
        X_train = np.linspace(0, 1, 100).reshape(-1, 1)
        pipe._fit_tokenizer(X_train)

        X_extreme = np.array([[-100.0], [100.0]])
        tokens = pipe._tokenize(X_extreme)
        assert tokens[0, 0] == 0
        assert tokens[1, 0] == 7  # vocab_size - 1

    def test_integer_dtype(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=32)
        )
        X, _ = _make_data(30, d=2)
        pipe._fit_tokenizer(X)
        tokens = pipe._tokenize(X)
        assert np.issubdtype(tokens.dtype, np.integer)

    def test_unfitted_raises(self) -> None:
        pipe = TokenizedTransformerPipeline()
        X, _ = _make_data(10)
        with pytest.raises(RuntimeError, match="not fitted"):
            pipe._tokenize(X)


# ---------------------------------------------------------------------------
# TestCalibrateTemperature
# ---------------------------------------------------------------------------


class TestCalibrateTemperature:
    def test_returns_positive(self) -> None:
        pipe = TokenizedTransformerPipeline()
        logits = np.array([0.5, -0.5, 1.0, -1.0, 0.0])
        y = np.array([1, 0, 1, 0, 1], dtype=np.float64)
        t = pipe._calibrate_temperature(logits, y)
        assert t > 0

    def test_reasonable_range(self) -> None:
        pipe = TokenizedTransformerPipeline()
        logits = np.array([2.0, -2.0, 1.5, -1.5])
        y = np.array([1, 0, 1, 0], dtype=np.float64)
        t = pipe._calibrate_temperature(logits, y)
        assert 0.1 <= t <= 5.0


# ---------------------------------------------------------------------------
# TestApplyCalibration
# ---------------------------------------------------------------------------


class TestApplyCalibration:
    def test_identity_at_temp_1(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(temperature=1.0)
        )
        pipe._temperature = 1.0
        result = pipe._apply_calibration(0.7)
        assert abs(result - 0.7) < 1e-6

    def test_softens_with_high_temp(self) -> None:
        """Temperature > 1 moves predictions toward 0.5."""
        pipe = TokenizedTransformerPipeline()
        pipe._temperature = 3.0
        # 0.9 is very confident; high T should pull it toward 0.5
        cal = pipe._apply_calibration(0.9)
        assert 0.5 < cal < 0.9

    def test_sharpens_with_low_temp(self) -> None:
        """Temperature < 1 moves predictions away from 0.5."""
        pipe = TokenizedTransformerPipeline()
        pipe._temperature = 0.3
        # 0.7 should be pushed further from 0.5
        cal = pipe._apply_calibration(0.7)
        assert cal > 0.7

    def test_none_calibration_passthrough(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(calibration_method="none")
        )
        pipe._temperature = 2.0  # should be ignored
        result = pipe._apply_calibration(0.8)
        assert result == 0.8


# ---------------------------------------------------------------------------
# TestPredict
# ---------------------------------------------------------------------------


class TestPredict:
    def test_predict_mocked_model(self) -> None:
        """Test predict with mocked torch model."""
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=8, calibration_method="none")
        )
        X, _ = _make_data(10, d=3)
        pipe._fit_tokenizer(X)
        pipe._fitted = True
        pipe._temperature = 1.0

        # Mock the model forward pass
        mock_model = MagicMock()
        mock_model.eval = MagicMock()
        pipe._model = mock_model

        # Mock _forward_logits to return known logits
        logits = np.zeros(10, dtype=np.float32)
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                results = pipe.predict(X)

        assert len(results) == 10
        for r in results:
            assert isinstance(r, TokenizedTransformerResult)
            assert 0.0 <= r.raw_prob <= 1.0
            assert 0.0 <= r.calibrated_prob <= 1.0
            assert len(r.token_sequence) == 3  # n_features
            assert r.n_tokens == 3

    def test_predict_result_structure(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=4, calibration_method="none")
        )
        X, _ = _make_data(5, d=2)
        pipe._fit_tokenizer(X)
        pipe._fitted = True
        pipe._temperature = 1.0

        logits = np.array([0.0, 1.0, -1.0, 2.0, -2.0], dtype=np.float32)
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                results = pipe.predict(X)

        # logit=0 -> prob=0.5
        assert abs(results[0].raw_prob - 0.5) < 1e-4
        # logit=1 -> prob>0.5
        assert results[1].raw_prob > 0.5
        # logit=-1 -> prob<0.5
        assert results[2].raw_prob < 0.5


# ---------------------------------------------------------------------------
# TestPredictProba
# ---------------------------------------------------------------------------


class TestPredictProba:
    def test_returns_ndarray(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=4, calibration_method="none")
        )
        X, _ = _make_data(8, d=2)
        pipe._fit_tokenizer(X)
        pipe._fitted = True
        pipe._temperature = 1.0

        logits = np.zeros(8, dtype=np.float32)
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                probs = pipe.predict_proba(X)

        assert isinstance(probs, np.ndarray)
        assert len(probs) == 8
        assert all(0.0 <= p <= 1.0 for p in probs)

    def test_proba_matches_predict(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=4, calibration_method="none")
        )
        X, _ = _make_data(5, d=2)
        pipe._fit_tokenizer(X)
        pipe._fitted = True
        pipe._temperature = 1.0

        logits = np.array([0.5, -0.5, 1.0, -1.0, 0.0], dtype=np.float32)
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                results = pipe.predict(X)
                # Reset mock for second call
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                probs = pipe.predict_proba(X)

        for i, r in enumerate(results):
            assert abs(probs[i] - r.calibrated_prob) < 1e-10


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_unfitted_predict_raises(self) -> None:
        pipe = TokenizedTransformerPipeline()
        X, _ = _make_data(5)
        with patch(
            "sibyl.learning.tokenized_transformer._check_torch",
            return_value=None,
        ):
            with pytest.raises(RuntimeError, match="not fitted"):
                pipe.predict(X)

    def test_unfitted_predict_proba_raises(self) -> None:
        pipe = TokenizedTransformerPipeline()
        X, _ = _make_data(5)
        with patch(
            "sibyl.learning.tokenized_transformer._check_torch",
            return_value=None,
        ):
            with pytest.raises(RuntimeError, match="not fitted"):
                pipe.predict_proba(X)

    def test_single_sample(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=4, calibration_method="none")
        )
        X, _ = _make_data(20, d=2)
        pipe._fit_tokenizer(X)
        pipe._fitted = True
        pipe._temperature = 1.0

        single = X[0:1]
        logits = np.array([0.0], dtype=np.float32)
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                results = pipe.predict(single)
        assert len(results) == 1

    def test_1d_input_reshaped(self) -> None:
        pipe = TokenizedTransformerPipeline(
            TokenizedTransformerConfig(vocab_size=4, calibration_method="none")
        )
        X_train = np.random.default_rng(42).standard_normal((20, 1))
        pipe._fit_tokenizer(X_train)
        pipe._fitted = True
        pipe._temperature = 1.0

        X_1d = np.array([0.5])  # 1D input
        logits = np.array([0.0], dtype=np.float32)
        with patch.object(pipe, "_forward_logits", return_value=logits):
            with patch(
                "sibyl.learning.tokenized_transformer._check_torch",
                return_value=None,
            ):
                results = pipe.predict(X_1d)
        assert len(results) == 1

    def test_fit_requires_torch(self) -> None:
        """fit() should raise RuntimeError when torch is missing."""
        pipe = TokenizedTransformerPipeline()
        X, y = _make_data(10)
        with patch(
            "sibyl.learning.tokenized_transformer.torch",
            None,
        ):
            with pytest.raises(RuntimeError, match="requires PyTorch"):
                pipe.fit(X, y)


# ---------------------------------------------------------------------------
# Utility function tests
# ---------------------------------------------------------------------------


class TestUtilFunctions:
    def test_sigmoid_at_zero(self) -> None:
        assert abs(_sigmoid(0.0) - 0.5) < 1e-10

    def test_sigmoid_large_positive(self) -> None:
        assert _sigmoid(100.0) > 0.999

    def test_sigmoid_large_negative(self) -> None:
        assert _sigmoid(-100.0) < 0.001

    def test_logit_at_half(self) -> None:
        assert abs(_logit(0.5)) < 1e-10

    def test_logit_sigmoid_roundtrip(self) -> None:
        for p in [0.1, 0.3, 0.5, 0.7, 0.9]:
            assert abs(_sigmoid(_logit(p)) - p) < 1e-6
