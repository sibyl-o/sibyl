"""Tests for neural calibration: Temperature Scaling + Focal Loss."""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from sibyl.learning.neural_calibration import (
    FocalLoss,
    TemperatureScaler,
    _logit,
    _sigmoid,
)

try:
    import torch
    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

class TestHelpers:
    """Tests for internal helper functions."""

    def test_logit_inverse_of_sigmoid(self) -> None:
        """logit and sigmoid are inverses."""
        for p in [0.1, 0.25, 0.5, 0.75, 0.9]:
            assert abs(_sigmoid(_logit(p)) - p) < 1e-10

    def test_sigmoid_at_zero(self) -> None:
        """sigmoid(0) = 0.5."""
        assert abs(_sigmoid(0.0) - 0.5) < 1e-10

    def test_sigmoid_negative_branch(self) -> None:
        """sigmoid works correctly for negative inputs."""
        assert _sigmoid(-10.0) < 0.001
        assert _sigmoid(-10.0) > 0.0


# ---------------------------------------------------------------------------
# TemperatureScaler — pure-math tests (no torch required)
# ---------------------------------------------------------------------------

class TestTemperatureScalerTransform:
    """Tests for TemperatureScaler.transform() — pure math, no torch."""

    def test_identity_at_T1(self) -> None:
        """T=1 is the identity transform."""
        scaler = TemperatureScaler(initial_temperature=1.0)
        for p in [0.1, 0.2, 0.3, 0.5, 0.7, 0.8, 0.9]:
            assert abs(scaler.transform(p) - p) < 1e-10, f"Failed at p={p}"

    def test_softens_at_T_gt_1(self) -> None:
        """T > 1 should move predictions toward 0.5 (soften)."""
        scaler = TemperatureScaler(initial_temperature=2.0)
        # Predictions > 0.5 should decrease
        assert scaler.transform(0.9) < 0.9
        assert scaler.transform(0.8) < 0.8
        # Predictions < 0.5 should increase
        assert scaler.transform(0.1) > 0.1
        assert scaler.transform(0.2) > 0.2

    def test_sharpens_at_T_lt_1(self) -> None:
        """T < 1 should move predictions away from 0.5 (sharpen)."""
        scaler = TemperatureScaler(initial_temperature=0.5)
        # Predictions > 0.5 should increase
        assert scaler.transform(0.7) > 0.7
        assert scaler.transform(0.8) > 0.8
        # Predictions < 0.5 should decrease
        assert scaler.transform(0.3) < 0.3
        assert scaler.transform(0.2) < 0.2

    def test_transform_0_5_always_0_5(self) -> None:
        """transform(0.5) = 0.5 regardless of T (logit(0.5)=0, 0/T=0, sigmoid(0)=0.5)."""
        for T in [0.1, 0.5, 1.0, 2.0, 5.0, 10.0]:
            scaler = TemperatureScaler(initial_temperature=T)
            result = scaler.transform(0.5)
            assert abs(result - 0.5) < 1e-10, f"Failed at T={T}: got {result}"

    def test_bounds_clamped(self) -> None:
        """Temperature is clamped to [T_MIN, T_MAX]."""
        scaler_low = TemperatureScaler(initial_temperature=0.001)
        assert scaler_low.temperature == TemperatureScaler.T_MIN

        scaler_high = TemperatureScaler(initial_temperature=100.0)
        assert scaler_high.temperature == TemperatureScaler.T_MAX

    def test_monotonicity(self) -> None:
        """Higher input prob -> higher output prob (monotonic)."""
        scaler = TemperatureScaler(initial_temperature=1.5)
        prev = 0.0
        for i in range(1, 100):
            p = i / 100.0
            result = scaler.transform(p)
            assert result >= prev, f"Not monotonic at p={p}: {result} < {prev}"
            prev = result

    def test_output_in_0_1(self) -> None:
        """Output is always in [0, 1] and finite."""
        for T in [0.1, 0.5, 1.0, 2.0, 10.0]:
            scaler = TemperatureScaler(initial_temperature=T)
            for p in [0.001, 0.01, 0.1, 0.5, 0.9, 0.99, 0.999]:
                result = scaler.transform(p)
                assert 0.0 <= result <= 1.0, (
                    f"Out of bounds: T={T}, p={p}, result={result}"
                )
                assert math.isfinite(result)

    def test_numerical_stability_near_zero(self) -> None:
        """Transform handles probabilities very close to 0."""
        scaler = TemperatureScaler(initial_temperature=1.5)
        result = scaler.transform(1e-10)
        assert math.isfinite(result)
        assert 0.0 < result < 1.0

    def test_numerical_stability_near_one(self) -> None:
        """Transform handles probabilities very close to 1."""
        scaler = TemperatureScaler(initial_temperature=1.5)
        result = scaler.transform(1.0 - 1e-10)
        assert math.isfinite(result)
        assert 0.0 < result < 1.0

    def test_transform_batch_matches_individual(self) -> None:
        """transform_batch matches element-wise transform calls."""
        scaler = TemperatureScaler(initial_temperature=1.8)
        probs = np.array([0.1, 0.3, 0.5, 0.7, 0.9])
        batch_result = scaler.transform_batch(probs)
        individual = np.array([scaler.transform(p) for p in probs])
        np.testing.assert_allclose(batch_result, individual, atol=1e-10)

    def test_transform_batch_preserves_shape(self) -> None:
        """transform_batch returns array of same shape as input."""
        scaler = TemperatureScaler(initial_temperature=1.5)
        probs = np.array([0.2, 0.4, 0.6, 0.8])
        result = scaler.transform_batch(probs)
        assert result.shape == probs.shape

    def test_save_load_roundtrip(self, tmp_path) -> None:
        """Save/load preserves temperature exactly."""
        scaler = TemperatureScaler(initial_temperature=1.734)
        path = tmp_path / "temp_scaler.json"
        scaler.save(path)

        loaded = TemperatureScaler.load(path)
        assert loaded.temperature == scaler.temperature

        # Verify JSON structure
        data = json.loads(path.read_text())
        assert "temperature" in data
        assert data["temperature"] == 1.734


# ---------------------------------------------------------------------------
# TemperatureScaler — torch-dependent tests
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")
class TestTemperatureScalerFit:
    """Tests for TemperatureScaler.fit() — requires torch."""

    def test_fit_overconfident_T_gt_1(self) -> None:
        """Fitting on overconfident predictions should yield T > 1."""
        rng = np.random.default_rng(42)
        # Model predicts 0.9 for cases where truth is ~0.6
        n = 500
        probs = np.full(n, 0.9)
        labels = rng.binomial(1, 0.6, size=n)

        scaler = TemperatureScaler()
        scaler.fit(probs, labels)
        assert scaler.temperature > 1.0, (
            f"Expected T > 1 for overconfident data, got T={scaler.temperature}"
        )

    def test_fit_underconfident_T_lt_1(self) -> None:
        """Fitting on underconfident predictions should yield T < 1."""
        rng = np.random.default_rng(42)
        # Model predicts 0.55 for cases where truth is ~0.9
        n = 500
        probs = np.full(n, 0.55)
        labels = rng.binomial(1, 0.9, size=n)

        scaler = TemperatureScaler()
        scaler.fit(probs, labels)
        assert scaler.temperature < 1.0, (
            f"Expected T < 1 for underconfident data, got T={scaler.temperature}"
        )

    def test_fit_reduces_nll(self) -> None:
        """NLL should decrease (or not worsen) after fitting."""
        rng = np.random.default_rng(123)
        n = 500
        # Overconfident predictions
        true_p = rng.uniform(0.2, 0.8, size=n)
        model_probs = np.clip(true_p * 1.5 - 0.25, 0.05, 0.95)
        labels = rng.binomial(1, true_p)

        def nll(probs, labels_arr, T):
            eps = 1e-7
            clamped = np.clip(probs, eps, 1.0 - eps)
            logits = np.log(clamped / (1.0 - clamped))
            scaled = logits / T
            # sigmoid
            sig = np.where(scaled >= 0, 1.0 / (1.0 + np.exp(-scaled)),
                           np.exp(scaled) / (1.0 + np.exp(scaled)))
            sig = np.clip(sig, eps, 1.0 - eps)
            return -np.mean(labels_arr * np.log(sig) + (1 - labels_arr) * np.log(1 - sig))

        nll_before = nll(model_probs, labels, 1.0)

        scaler = TemperatureScaler()
        scaler.fit(model_probs, labels)

        nll_after = nll(model_probs, labels, scaler.temperature)
        assert nll_after <= nll_before + 0.001, (
            f"NLL worsened: {nll_before:.4f} -> {nll_after:.4f}"
        )

    def test_fit_empty_raises(self) -> None:
        """Empty input raises ValueError."""
        scaler = TemperatureScaler()
        with pytest.raises(ValueError, match="must not be empty"):
            scaler.fit([], [])

    def test_fit_mismatched_raises(self) -> None:
        """Mismatched shapes raise ValueError."""
        scaler = TemperatureScaler()
        with pytest.raises(ValueError, match="same shape"):
            scaler.fit([0.5, 0.6], [1])

    def test_fit_single_sample(self) -> None:
        """Single sample should not crash."""
        scaler = TemperatureScaler()
        scaler.fit([0.8], [1])
        assert TemperatureScaler.T_MIN <= scaler.temperature <= TemperatureScaler.T_MAX

    def test_fit_well_calibrated_near_identity(self) -> None:
        """Fitting on well-calibrated data should yield T close to 1."""
        rng = np.random.default_rng(42)
        n = 1000
        true_p = rng.uniform(0.1, 0.9, size=n)
        labels = rng.binomial(1, true_p)

        scaler = TemperatureScaler()
        scaler.fit(true_p, labels)
        assert 0.8 < scaler.temperature < 1.2, (
            f"Expected T near 1 for well-calibrated data, got T={scaler.temperature}"
        )


# ---------------------------------------------------------------------------
# FocalLoss — pure-numpy tests (no torch required)
# ---------------------------------------------------------------------------

class TestFocalLossNumpy:
    """Tests for FocalLoss.compute_numpy() — no torch required."""

    def test_gamma_0_approx_bce(self) -> None:
        """gamma=0 should give weighted binary cross-entropy."""
        alpha = 0.5  # equal weighting
        fl = FocalLoss(gamma=0.0, alpha=alpha)
        probs = np.array([0.9, 0.1, 0.7, 0.3])
        labels = np.array([1, 0, 1, 0])

        focal_val = fl.compute_numpy(probs, labels)

        # Manual weighted BCE
        eps = 1e-7
        p = np.clip(probs, eps, 1 - eps)
        p_t = np.where(labels == 1, p, 1 - p)
        alpha_t = np.where(labels == 1, alpha, 1 - alpha)
        bce = float(-np.mean(alpha_t * np.log(p_t)))

        assert abs(focal_val - bce) < 1e-6, (
            f"gamma=0 focal ({focal_val}) != weighted BCE ({bce})"
        )

    def test_easy_examples_downweighted(self) -> None:
        """With gamma > 0, easy examples (high p_t) should contribute less."""
        fl_0 = FocalLoss(gamma=0.0, alpha=0.5)
        fl_2 = FocalLoss(gamma=2.0, alpha=0.5)

        # Easy example: correct prediction with high confidence
        probs_easy = np.array([0.95])
        labels_easy = np.array([1])

        loss_0 = fl_0.compute_numpy(probs_easy, labels_easy)
        loss_2 = fl_2.compute_numpy(probs_easy, labels_easy)

        # Focal loss should be much smaller for easy examples
        assert loss_2 < loss_0, "Focal loss should downweight easy examples"

    def test_hard_examples_full_weight(self) -> None:
        """Hard examples (low p_t) should retain more weight under focal loss."""
        fl_0 = FocalLoss(gamma=0.0, alpha=0.5)
        fl_2 = FocalLoss(gamma=2.0, alpha=0.5)

        # Hard example: wrong prediction
        probs_hard = np.array([0.1])
        labels_hard = np.array([1])

        loss_0 = fl_0.compute_numpy(probs_hard, labels_hard)
        loss_2 = fl_2.compute_numpy(probs_hard, labels_hard)

        # For hard examples, focal loss is closer to standard (less downweighting)
        ratio = loss_2 / loss_0
        # (1 - 0.1)^2 = 0.81, so focal is ~81% of standard
        assert ratio > 0.7, f"Hard example focal ratio too low: {ratio}"

    def test_always_positive(self) -> None:
        """Focal loss is always >= 0."""
        fl = FocalLoss(gamma=2.0, alpha=0.25)
        rng = np.random.default_rng(42)
        for _ in range(20):
            probs = rng.uniform(0.01, 0.99, size=50)
            labels = rng.integers(0, 2, size=50)
            loss = fl.compute_numpy(probs, labels)
            assert loss >= 0.0, f"Negative focal loss: {loss}"

    def test_alpha_effect(self) -> None:
        """Higher alpha gives more weight to positive examples."""
        # Use asymmetric p_t: positive example is hard (p_t=0.3),
        # negative example is easy (p_t=0.9 for neg class, i.e. pred=0.1)
        probs = np.array([0.3, 0.1])
        labels = np.array([1, 0])

        fl_low_alpha = FocalLoss(gamma=2.0, alpha=0.2)
        fl_high_alpha = FocalLoss(gamma=2.0, alpha=0.8)

        loss_low = fl_low_alpha.compute_numpy(probs, labels)
        loss_high = fl_high_alpha.compute_numpy(probs, labels)

        # The hard positive example gets more weight with high alpha,
        # while the easy negative gets less weight with high alpha.
        # Since the positive contributes more loss (it's harder),
        # high alpha should give higher total loss.
        assert loss_high > loss_low, (
            f"Higher alpha should increase loss when positives are harder: "
            f"alpha=0.2: {loss_low}, alpha=0.8: {loss_high}"
        )

    def test_gamma_effect(self) -> None:
        """Higher gamma downweights easy examples more."""
        probs = np.array([0.95, 0.05])  # easy correct predictions
        labels = np.array([1, 0])

        fl_1 = FocalLoss(gamma=1.0, alpha=0.5)
        fl_3 = FocalLoss(gamma=3.0, alpha=0.5)

        loss_1 = fl_1.compute_numpy(probs, labels)
        loss_3 = fl_3.compute_numpy(probs, labels)

        # Higher gamma -> more downweighting -> lower loss on easy examples
        assert loss_3 < loss_1, (
            f"Higher gamma should give lower loss on easy examples: "
            f"gamma=1: {loss_1}, gamma=3: {loss_3}"
        )

    def test_invalid_gamma_raises(self) -> None:
        """Negative gamma should raise ValueError."""
        with pytest.raises(ValueError, match="gamma"):
            FocalLoss(gamma=-1.0)

    def test_invalid_alpha_raises(self) -> None:
        """Alpha outside (0, 1) should raise ValueError."""
        with pytest.raises(ValueError, match="alpha"):
            FocalLoss(alpha=0.0)
        with pytest.raises(ValueError, match="alpha"):
            FocalLoss(alpha=1.0)


# ---------------------------------------------------------------------------
# FocalLoss — torch-dependent tests
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")
class TestFocalLossTorch:
    """Tests for FocalLoss.__call__() — requires torch."""

    def test_call_returns_scalar_tensor(self) -> None:
        """__call__ should return a scalar tensor."""
        fl = FocalLoss(gamma=2.0, alpha=0.25)
        preds = torch.tensor([0.9, 0.1, 0.7])
        targets = torch.tensor([1.0, 0.0, 1.0])
        loss = fl(preds, targets)
        assert loss.dim() == 0, "Loss should be a scalar tensor"

    def test_compute_numpy_matches_torch_call(self) -> None:
        """compute_numpy and __call__ should produce the same values."""
        fl = FocalLoss(gamma=2.0, alpha=0.25)

        rng = np.random.default_rng(42)
        probs_np = rng.uniform(0.05, 0.95, size=100)
        labels_np = rng.integers(0, 2, size=100).astype(float)

        numpy_loss = fl.compute_numpy(probs_np, labels_np)
        torch_loss = fl(
            torch.tensor(probs_np, dtype=torch.float64),
            torch.tensor(labels_np, dtype=torch.float64),
        ).item()

        assert abs(numpy_loss - torch_loss) < 1e-6, (
            f"numpy ({numpy_loss}) != torch ({torch_loss})"
        )

    def test_torch_gamma0_matches_numpy_gamma0(self) -> None:
        """Both backends agree at gamma=0 (plain BCE case)."""
        fl = FocalLoss(gamma=0.0, alpha=0.5)
        probs_np = np.array([0.8, 0.2, 0.6, 0.4])
        labels_np = np.array([1.0, 0.0, 1.0, 0.0])

        numpy_val = fl.compute_numpy(probs_np, labels_np)
        torch_val = fl(
            torch.tensor(probs_np),
            torch.tensor(labels_np),
        ).item()

        assert abs(numpy_val - torch_val) < 1e-5

    def test_torch_gradients_flow(self) -> None:
        """Loss should support backward() for gradient computation."""
        fl = FocalLoss(gamma=2.0, alpha=0.25)
        preds = torch.tensor([0.7, 0.3], requires_grad=True)
        targets = torch.tensor([1.0, 0.0])
        loss = fl(preds, targets)
        loss.backward()
        assert preds.grad is not None
        assert preds.grad.shape == preds.shape
