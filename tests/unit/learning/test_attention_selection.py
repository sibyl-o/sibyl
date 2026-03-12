"""Tests for TabNet-style attention feature selection."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.attention_selection import (
    AttentionFeatureSelector,
    AttentionResult,
    AttentionSelectorConfig,
)

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestConfig:
    def test_config_defaults(self) -> None:
        cfg = AttentionSelectorConfig()
        assert cfg.n_steps == 3
        assert cfg.relaxation_factor == 1.5
        assert cfg.hidden_dim == 64
        assert cfg.n_epochs == 100
        assert cfg.lr == 1e-3
        assert cfg.top_k is None


# ---------------------------------------------------------------------------
# Sparsemax
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestSparsemax:
    def test_sparsemax_basic(self) -> None:
        from sibyl.learning.attention_selection import _sparsemax

        z = torch.tensor([[2.0, 1.0, 0.0]])
        out = _sparsemax(z)
        # Must sum to 1
        assert abs(out.sum().item() - 1.0) < 1e-5
        # Smallest element should be zeroed out (true sparsity)
        assert out[0, -1].item() == 0.0
        # All non-negative
        assert (out >= 0.0).all()


# ---------------------------------------------------------------------------
# Fit / transform (requires torch)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestFitTransform:
    @staticmethod
    def _make_data(
        n: int = 100, n_features: int = 20, seed: int = 42
    ) -> tuple[np.ndarray, np.ndarray]:
        rng = np.random.default_rng(seed)
        X = rng.standard_normal((n, n_features)).astype(np.float32)
        # Label driven by first 3 features only
        logits = X[:, 0] + X[:, 1] - X[:, 2]
        y = (logits > 0).astype(np.float32)
        return X, y

    def test_fit_returns_result(self) -> None:
        X, y = self._make_data()
        selector = AttentionFeatureSelector(
            AttentionSelectorConfig(n_epochs=30)
        )
        result = selector.fit(X, y)

        assert isinstance(result, AttentionResult)
        assert len(result.selected_features) > 0
        assert result.feature_masks.shape[0] == 3  # n_steps
        assert result.feature_masks.shape[1] == X.shape[1]
        assert result.importances.shape == (X.shape[1],)
        assert abs(result.importances.sum() - 1.0) < 1e-5

    def test_transform_reduces_features(self) -> None:
        X, y = self._make_data()
        selector = AttentionFeatureSelector(
            AttentionSelectorConfig(n_epochs=30, top_k=5)
        )
        selector.fit(X, y)
        X_out = selector.transform(X)

        assert X_out.shape[0] == X.shape[0]
        assert X_out.shape[1] == 5

    def test_fit_transform_equivalent(self) -> None:
        X, y = self._make_data(seed=99)
        cfg = AttentionSelectorConfig(n_epochs=30, top_k=5)

        sel_a = AttentionFeatureSelector(cfg)
        sel_a.fit(X, y)
        out_a = sel_a.transform(X)

        sel_b = AttentionFeatureSelector(cfg)
        out_b = sel_b.fit_transform(X, y)

        # Both should select same number of columns
        assert out_a.shape[1] == out_b.shape[1]

    def test_transform_before_fit_raises(self) -> None:
        selector = AttentionFeatureSelector()
        with pytest.raises(RuntimeError, match="Must call fit"):
            selector.transform(np.zeros((5, 3)))


# ---------------------------------------------------------------------------
# Torch unavailable
# ---------------------------------------------------------------------------


class TestTorchUnavailable:
    def test_torch_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When torch is None, fit() raises ImportError."""
        import sibyl.learning.attention_selection as mod

        monkeypatch.setattr(mod, "torch", None)
        selector = AttentionFeatureSelector()
        with pytest.raises(ImportError, match="PyTorch"):
            selector.fit(np.zeros((10, 5)), np.zeros(10))
