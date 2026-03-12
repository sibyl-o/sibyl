"""Tests for NeuralStacker MLP ensemble."""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.neural_stacker import NeuralStacker


# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def expert_names() -> list[str]:
    return ["ml", "bs", "tft"]


@pytest.fixture
def stacker(expert_names: list[str]) -> NeuralStacker:
    return NeuralStacker(expert_names=expert_names, max_epochs=200)


def _make_training_data(
    n: int = 500,
    n_experts: int = 3,
    seed: int = 42,
) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """Generate correlated expert predictions + labels."""
    rng = np.random.default_rng(seed)
    # True probability
    p_true = rng.uniform(0.2, 0.8, n)
    labels = (rng.random(n) < p_true).astype(int)

    preds: dict[str, np.ndarray] = {}
    names = ["ml", "bs", "tft", "chronos", "mamba"][:n_experts]
    for name in names:
        noise = rng.normal(0, 0.1, n)
        preds[name] = np.clip(p_true + noise, 0.01, 0.99)

    return preds, labels


# ===================================================================
# Construction
# ===================================================================


class TestConstruction:
    def test_init_default(self, expert_names: list[str]) -> None:
        s = NeuralStacker(expert_names=expert_names)
        assert s.expert_names == expert_names
        assert not s.fitted

    def test_init_with_context(self) -> None:
        s = NeuralStacker(expert_names=["ml"], context_dim=3)
        assert not s.fitted

    def test_unfitted_combine_returns_average(self) -> None:
        """Before fitting, combine() returns simple average."""
        s = NeuralStacker(expert_names=["ml", "bs"])
        p = s.combine({"ml": 0.8, "bs": 0.6})
        assert abs(p - 0.7) < 1e-6


# ===================================================================
# Fitting
# ===================================================================


class TestFit:
    def test_fit_basic(self, stacker: NeuralStacker) -> None:
        preds, labels = _make_training_data()
        stacker.fit(preds, labels)
        assert stacker.fitted

    def test_fit_empty_labels(self, stacker: NeuralStacker) -> None:
        """Empty labels → no-op."""
        stacker.fit({"ml": np.array([]), "bs": np.array([]), "tft": np.array([])}, np.array([]))
        assert not stacker.fitted

    def test_fit_reduces_loss(self) -> None:
        """Training should improve over random."""
        s = NeuralStacker(expert_names=["ml", "bs"], max_epochs=100)
        preds, labels = _make_training_data(n=300, n_experts=2)
        s.fit(preds, labels)
        assert s.fitted

        # Predictions should be reasonable (not all 0.5)
        p = s.combine({"ml": 0.9, "bs": 0.85})
        assert p > 0.5

        p_low = s.combine({"ml": 0.1, "bs": 0.15})
        assert p_low < 0.5

    def test_fit_with_context(self) -> None:
        """Fitting with context features."""
        s = NeuralStacker(expert_names=["ml", "bs"], context_dim=2, max_epochs=50)
        preds, labels = _make_training_data(n=200, n_experts=2)
        rng = np.random.default_rng(99)
        context = rng.random((200, 2))
        s.fit(preds, labels, context=context)
        assert s.fitted

    def test_fit_missing_expert(self) -> None:
        """Missing expert → padded with 0.5."""
        s = NeuralStacker(expert_names=["ml", "bs", "tft"], max_epochs=30)
        preds, labels = _make_training_data(n=200, n_experts=2)
        # Only provide ml and bs, not tft
        s.fit(preds, labels)
        assert s.fitted


# ===================================================================
# Combine
# ===================================================================


class TestCombine:
    def test_combine_output_range(self, stacker: NeuralStacker) -> None:
        preds, labels = _make_training_data()
        stacker.fit(preds, labels)
        p = stacker.combine({"ml": 0.7, "bs": 0.6, "tft": 0.65})
        assert 0.0 <= p <= 1.0

    def test_combine_missing_expert(self, stacker: NeuralStacker) -> None:
        """Missing expert defaults to 0.5."""
        preds, labels = _make_training_data()
        stacker.fit(preds, labels)
        p = stacker.combine({"ml": 0.7})  # bs and tft missing
        assert 0.0 <= p <= 1.0

    def test_combine_with_context(self) -> None:
        s = NeuralStacker(expert_names=["ml", "bs"], context_dim=2, max_epochs=50)
        preds, labels = _make_training_data(n=200, n_experts=2)
        ctx = np.random.default_rng(42).random((200, 2))
        s.fit(preds, labels, context=ctx)
        p = s.combine({"ml": 0.7, "bs": 0.6}, context={"ctx_0": 0.5, "ctx_1": 0.3})
        assert 0.0 <= p <= 1.0

    def test_combine_extreme_inputs(self, stacker: NeuralStacker) -> None:
        preds, labels = _make_training_data()
        stacker.fit(preds, labels)
        # All experts very confident YES
        p_high = stacker.combine({"ml": 0.99, "bs": 0.99, "tft": 0.99})
        assert p_high > 0.5
        # All experts very confident NO
        p_low = stacker.combine({"ml": 0.01, "bs": 0.01, "tft": 0.01})
        assert p_low < 0.5


# ===================================================================
# Persistence
# ===================================================================


class TestPersistence:
    def test_save_load_roundtrip(self) -> None:
        s = NeuralStacker(expert_names=["ml", "bs"], max_epochs=30)
        preds, labels = _make_training_data(n=200, n_experts=2)
        s.fit(preds, labels)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "stacker.json"
            s.save(path)

            loaded = NeuralStacker.load(path)

        assert loaded.fitted
        assert loaded.expert_names == ["ml", "bs"]

        # Same predictions
        test_probs = {"ml": 0.7, "bs": 0.6}
        p1 = s.combine(test_probs)
        p2 = loaded.combine(test_probs)
        assert abs(p1 - p2) < 1e-10

    def test_save_unfitted_raises(self) -> None:
        s = NeuralStacker(expert_names=["ml"])
        with pytest.raises(RuntimeError, match="unfitted"):
            with tempfile.TemporaryDirectory() as tmpdir:
                s.save(Path(tmpdir) / "s.json")

    def test_save_creates_npz(self) -> None:
        s = NeuralStacker(expert_names=["ml", "bs"], max_epochs=10)
        preds, labels = _make_training_data(n=100, n_experts=2)
        s.fit(preds, labels)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "stacker.json"
            s.save(path)
            assert path.exists()
            assert path.with_suffix(".npz").exists()


# ===================================================================
# Calibration
# ===================================================================


class TestCalibration:
    def test_calibration_not_degenerate(self) -> None:
        """Predictions should span a range, not collapse to single value."""
        s = NeuralStacker(expert_names=["ml", "bs"], max_epochs=100)
        preds, labels = _make_training_data(n=500, n_experts=2)
        s.fit(preds, labels)

        outputs = []
        for ml_p in np.linspace(0.1, 0.9, 9):
            p = s.combine({"ml": ml_p, "bs": 0.5})
            outputs.append(p)

        # Should have meaningful spread
        assert max(outputs) - min(outputs) > 0.1, f"Degenerate range: {outputs}"

    def test_monotonicity(self) -> None:
        """Higher expert probs should generally yield higher output."""
        s = NeuralStacker(expert_names=["ml", "bs"], max_epochs=100)
        preds, labels = _make_training_data(n=500, n_experts=2)
        s.fit(preds, labels)

        p_low = s.combine({"ml": 0.2, "bs": 0.2})
        p_high = s.combine({"ml": 0.8, "bs": 0.8})
        assert p_high > p_low


# ============================================================
# Consensus Filter Tests (NeuralStacker)
# ============================================================


class TestNeuralStackerConsensusFilter:
    """Tests for the NeuralStacker consensus gate."""

    def test_agreement_passes(self):
        """Both experts agree → passes filter."""
        s = NeuralStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.8}
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 1.0
        assert not rejected
        assert filtered == probs

    def test_disagreement_rejected(self):
        """Experts disagree → rejected."""
        s = NeuralStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.3}
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.6)
        assert ratio == 0.5
        assert rejected
        assert filtered == {}

    def test_5_expert_partial_agreement(self):
        """5 experts, 4/5 agree → passes at 0.7 threshold."""
        experts = ["ml", "bs", "tft", "chronos", "mamba"]
        s = NeuralStacker(expert_names=experts)
        probs = {"ml": 0.7, "bs": 0.6, "tft": 0.8, "chronos": 0.3, "mamba": 0.9}
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.7)
        assert ratio == 0.8
        assert not rejected

    def test_disabled_at_zero(self):
        """min_agreement=0 disables filter."""
        s = NeuralStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7, "bs": 0.3}
        filtered, ratio, rejected = s.consensus_filter(probs, min_agreement=0.0)
        assert not rejected
        assert filtered == probs

    def test_single_expert_passes(self):
        """Single expert always passes."""
        s = NeuralStacker(expert_names=["ml", "bs"])
        probs = {"ml": 0.7}
        _, ratio, rejected = s.consensus_filter(probs, min_agreement=0.9)
        assert not rejected
        assert ratio == 1.0
