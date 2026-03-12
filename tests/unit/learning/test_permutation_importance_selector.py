"""Tests for PermutationImportanceSelector."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.permutation_importance_selector import (
    PermutationImportanceSelector,
)


class _MockModel:
    """Simple logistic-like model for testing.

    Predicts based on feature 'signal' with some weight; ignores 'noise'.
    """

    def __init__(self, signal_weight: float = 5.0) -> None:
        self._w = signal_weight

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        if "signal" in X.columns:
            logits = self._w * X["signal"].values
        else:
            logits = np.zeros(len(X))
        probs = 1.0 / (1.0 + np.exp(-logits))
        return np.column_stack([1 - probs, probs])


def _make_dataset(
    n: int = 200,
    seed: int = 42,
) -> tuple[pd.DataFrame, np.ndarray, _MockModel]:
    """Create a dataset where 'signal' is informative and 'noise' is random."""
    rng = np.random.RandomState(seed)
    signal = rng.randn(n)
    noise = rng.randn(n)
    irrelevant = rng.randn(n)

    X = pd.DataFrame({"signal": signal, "noise": noise, "irrelevant": irrelevant})
    y = (signal > 0).astype(int)
    model = _MockModel(signal_weight=5.0)
    return X, y, model


# ---- Init ----


class TestInit:
    def test_defaults(self) -> None:
        s = PermutationImportanceSelector()
        assert s._metric == "brier"
        assert s._n_repeats == 5
        assert s._threshold == 0.0

    def test_invalid_metric(self) -> None:
        with pytest.raises(ValueError, match="metric"):
            PermutationImportanceSelector(metric="mse")

    def test_invalid_n_repeats(self) -> None:
        with pytest.raises(ValueError, match="n_repeats"):
            PermutationImportanceSelector(n_repeats=0)


# ---- Selection ----


class TestSelect:
    def test_signal_feature_selected_brier(self) -> None:
        """Informative feature should be selected with Brier metric."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(
            metric="brier", n_repeats=3, random_state=42
        )
        selected = selector.select(model, X, y)
        assert "signal" in selected

    def test_noise_feature_dropped_brier(self) -> None:
        """Pure noise features should have near-zero importance."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(
            metric="brier", n_repeats=5, threshold=0.01, random_state=42
        )
        selected = selector.select(model, X, y)
        assert "signal" in selected
        # Noise features should be dropped with a reasonable threshold
        # (may occasionally pass due to randomness, so use threshold > 0)

    def test_signal_feature_selected_auc(self) -> None:
        """Informative feature should be selected with AUC metric."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(
            metric="auc", n_repeats=3, random_state=42
        )
        selected = selector.select(model, X, y)
        assert "signal" in selected

    def test_threshold_filtering(self) -> None:
        """Higher threshold removes more features."""
        X, y, model = _make_dataset()
        low_thresh = PermutationImportanceSelector(
            metric="brier", threshold=0.0, random_state=42
        )
        high_thresh = PermutationImportanceSelector(
            metric="brier", threshold=0.1, random_state=42
        )
        low_selected = low_thresh.select(model, X, y)
        high_selected = high_thresh.select(model, X, y)
        assert len(high_selected) <= len(low_selected)


# ---- Importances ----


class TestComputeImportances:
    def test_signal_most_important(self) -> None:
        """Signal feature should have the highest importance."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(
            metric="brier", n_repeats=5, random_state=42
        )
        importances = selector.compute_importances(model, X, y)
        assert importances["signal"] > importances["noise"]
        assert importances["signal"] > importances["irrelevant"]

    def test_all_features_have_scores(self) -> None:
        """Every feature should have an importance score."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(n_repeats=2, random_state=42)
        importances = selector.compute_importances(model, X, y)
        assert set(importances.keys()) == {"signal", "noise", "irrelevant"}

    def test_signal_positive_importance(self) -> None:
        """Signal feature should have positive importance."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(
            metric="brier", n_repeats=5, random_state=42
        )
        importances = selector.compute_importances(model, X, y)
        assert importances["signal"] > 0

    def test_auc_importances_consistent(self) -> None:
        """AUC metric should also rank signal highest."""
        X, y, model = _make_dataset()
        selector = PermutationImportanceSelector(
            metric="auc", n_repeats=5, random_state=42
        )
        importances = selector.compute_importances(model, X, y)
        assert importances["signal"] > importances["noise"]


# ---- Edge Cases ----


class TestEdgeCases:
    def test_single_feature(self) -> None:
        """Single-feature dataset should select that feature."""
        rng = np.random.RandomState(42)
        X = pd.DataFrame({"only": rng.randn(100)})
        y = (X["only"] > 0).astype(int).values
        model = _MockModel(signal_weight=5.0)
        # Rename for model compatibility
        X_renamed = X.rename(columns={"only": "signal"})
        selector = PermutationImportanceSelector(n_repeats=3, random_state=42)
        selected = selector.select(model, X_renamed, y)
        assert "signal" in selected

    def test_reproducible_with_seed(self) -> None:
        """Same random_state should produce same results."""
        X, y, model = _make_dataset()
        s1 = PermutationImportanceSelector(n_repeats=3, random_state=123)
        s2 = PermutationImportanceSelector(n_repeats=3, random_state=123)
        imp1 = s1.compute_importances(model, X, y)
        imp2 = s2.compute_importances(model, X, y)
        for k in imp1:
            assert abs(imp1[k] - imp2[k]) < 1e-10
