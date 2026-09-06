"""Tests for 3-parameter beta calibration (Kull et al. 2017)."""

from __future__ import annotations

import json
import math
import os

import pytest

from sibyl.learning.beta_calibration import BetaCalibrator


class TestBetaCalibrator:
    """Core BetaCalibrator unit tests."""

    def test_transform_identity_when_ab1_c0(self) -> None:
        """With a=1, b=1, c=0 the transform is logistic(log(p/(1-p))) = p."""
        cal = BetaCalibrator()
        # a=1, b=1, c=0: log_odds = log(p) + log(1-p) = log(p(1-p))
        # This is NOT identity — it's 1/(1+1/(p(1-p)))
        # Identity is a=1, b=-1, c=0: log_odds = log(p) - log(1-p) = logit(p)
        cal.a, cal.b, cal.c = 1.0, -1.0, 0.0
        for p in [0.1, 0.3, 0.5, 0.7, 0.9]:
            assert abs(cal.transform(p) - p) < 1e-6, f"Failed for p={p}"

    def test_transform_bounds(self) -> None:
        """Output is always in (0, 1)."""
        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 2.0, 0.5, 1.0
        for p in [0.001, 0.01, 0.1, 0.5, 0.9, 0.99, 0.999]:
            result = cal.transform(p)
            assert 0.0 < result < 1.0, f"Out of bounds for p={p}: {result}"

    def test_transform_monotonic(self) -> None:
        """With positive a and negative b, transform should be monotonically increasing."""
        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 1.5, -0.5, 0.0
        prev = 0.0
        for p_int in range(1, 100):
            p = p_int / 100.0
            result = cal.transform(p)
            assert result >= prev, f"Not monotonic at p={p}: {result} < {prev}"
            prev = result

    def test_save_load_roundtrip(self, tmp_path: object) -> None:
        """Save/load preserves parameters exactly."""
        from pathlib import Path

        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 1.234, -0.567, 0.891

        path = Path(str(tmp_path)) / "beta_cal.json"
        cal.save(path)

        loaded = BetaCalibrator.load(path)
        assert loaded.a == cal.a
        assert loaded.b == cal.b
        assert loaded.c == cal.c

        # Verify JSON structure
        data = json.loads(path.read_text())
        assert set(data.keys()) == {"a", "b", "c"}

    def test_numerical_stability_near_zero(self) -> None:
        """Transform handles probabilities very close to 0."""
        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 2.0, -1.0, 0.5
        result = cal.transform(1e-10)
        assert 0.0 < result < 1.0
        assert math.isfinite(result)

    def test_numerical_stability_near_one(self) -> None:
        """Transform handles probabilities very close to 1."""
        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 2.0, -1.0, 0.5
        result = cal.transform(1.0 - 1e-10)
        assert 0.0 < result < 1.0
        assert math.isfinite(result)

    def test_numerical_stability_extreme_params(self) -> None:
        """Transform is stable with extreme parameter values."""
        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 100.0, -50.0, 20.0
        # Should not raise, should return a finite value in (0, 1)
        for p in [0.01, 0.5, 0.99]:
            result = cal.transform(p)
            assert 0.0 <= result <= 1.0
            assert math.isfinite(result)

    def test_fit_on_perfect_calibration(self) -> None:
        """Fitting on already-calibrated data should yield near-identity."""
        cal = BetaCalibrator()
        # Generate well-calibrated data: p ≈ true frequency
        probs = [i / 20.0 + 0.025 for i in range(20)]  # 0.025 to 0.975
        labels = []
        import random

        rng = random.Random(42)
        # Repeat each prob 50 times for stable estimation
        all_probs = []
        for p in probs:
            for _ in range(50):
                all_probs.append(p)
                labels.append(1 if rng.random() < p else 0)

        cal.fit(all_probs, labels)

        # After fitting, transform should approximately preserve well-calibrated probs
        for p in [0.2, 0.5, 0.8]:
            result = cal.transform(p)
            assert abs(result - p) < 0.15, f"Expected near-identity for p={p}, got {result}"

    def test_fit_on_overconfident_model(self) -> None:
        """Beta cal should pull overconfident predictions toward center."""
        cal = BetaCalibrator()
        # Overconfident: model predicts 0.9 when truth is ~0.6
        probs = [0.9] * 100 + [0.1] * 100
        labels = [1] * 60 + [0] * 40 + [0] * 60 + [1] * 40

        cal.fit(probs, labels)

        # After fitting, 0.9 should be pulled down
        result = cal.transform(0.9)
        assert result < 0.85, f"Expected pull-down, got {result}"

    def test_reduces_brier_score(self) -> None:
        """Beta calibration should reduce (or not worsen) Brier score on calibration data."""
        cal = BetaCalibrator()
        import random

        rng = random.Random(123)

        # Generate slightly miscalibrated predictions
        true_probs = [rng.uniform(0.1, 0.9) for _ in range(500)]
        # Add overconfidence bias
        model_probs = [min(0.99, max(0.01, p * 1.3 - 0.15)) for p in true_probs]
        labels = [1 if rng.random() < tp else 0 for tp in true_probs]

        # Brier before
        brier_before = sum((p - y) ** 2 for p, y in zip(model_probs, labels)) / len(labels)

        cal.fit(model_probs, labels)

        # Brier after (on same set — in-sample, but should still improve)
        cal_probs = [cal.transform(p) for p in model_probs]
        brier_after = sum((p - y) ** 2 for p, y in zip(cal_probs, labels)) / len(labels)

        assert brier_after <= brier_before + 0.01, (
            f"Brier worsened: {brier_before:.4f} → {brier_after:.4f}"
        )

    def test_fit_validates_length(self) -> None:
        """Mismatched lengths raise ValueError."""
        cal = BetaCalibrator()
        with pytest.raises(ValueError, match="same length"):
            cal.fit([0.5, 0.6], [1])

    def test_fit_validates_empty(self) -> None:
        """Empty calibration set raises ValueError."""
        cal = BetaCalibrator()
        with pytest.raises(ValueError, match="must not be empty"):
            cal.fit([], [])

    def test_degenerates_to_platt(self) -> None:
        """When data fits a Platt sigmoid, beta cal should converge to similar output."""
        cal = BetaCalibrator()
        import random

        rng = random.Random(99)

        # Platt-style data: logistic(2*logit(p) + 0.5) is the true calibration
        model_probs = [rng.uniform(0.05, 0.95) for _ in range(500)]
        true_probs = []
        for p in model_probs:
            logit = math.log(p / (1.0 - p))
            true_p = 1.0 / (1.0 + math.exp(-(2.0 * logit + 0.5)))
            true_probs.append(true_p)

        labels = [1 if rng.random() < tp else 0 for tp in true_probs]

        cal.fit(model_probs, labels)

        # Beta cal should fit well — check a few calibrated values
        for p in [0.2, 0.5, 0.8]:
            logit = math.log(p / (1.0 - p))
            expected = 1.0 / (1.0 + math.exp(-(2.0 * logit + 0.5)))
            result = cal.transform(p)
            # Allow reasonable tolerance due to sampling noise
            assert abs(result - expected) < 0.15, (
                f"At p={p}: expected ~{expected:.3f}, got {result:.3f}"
            )

    def test_interrupted_save_leaves_prior_file_intact(
        self, tmp_path: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A crash mid-save (os.replace fails) must not corrupt or drop the prior file."""
        from pathlib import Path

        path = Path(str(tmp_path)) / "beta_cal.json"

        cal = BetaCalibrator()
        cal.a, cal.b, cal.c = 1.0, 1.0, 0.0
        cal.save(path)
        original = path.read_text()

        def _raise_replace(_src: str, _dst: str) -> None:
            raise OSError("simulated crash mid-replace")

        monkeypatch.setattr(os, "replace", _raise_replace)

        cal.a, cal.b, cal.c = 9.0, 9.0, 9.0
        with pytest.raises(OSError, match="simulated crash mid-replace"):
            cal.save(path)

        # Original file untouched, and no stray tmp file left behind.
        assert path.read_text() == original
        leftovers = [p for p in path.parent.iterdir() if p != path]
        assert leftovers == []
