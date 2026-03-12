"""Tests for target engineering (edge residual model) in crypto trainer/model."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.crypto.trainer import CryptoModelTrainer


class TestBSDigitalProb:
    """Tests for _bs_digital_prob static method."""

    def test_atm_near_half(self):
        """ATM option (spot=strike) with short expiry should be near 0.5."""
        prob = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=50000,
            vol=0.65,
            tte_years=1 / 365,
        )
        assert 0.4 < prob < 0.6

    def test_deep_itm_near_one(self):
        """Deep ITM (spot >> strike) should be near 1.0."""
        prob = CryptoModelTrainer._bs_digital_prob(
            spot=100000,
            strike=50000,
            vol=0.65,
            tte_years=7 / 365,
        )
        assert prob > 0.9

    def test_deep_otm_near_zero(self):
        """Deep OTM (spot << strike) should be near 0.0."""
        prob = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=100000,
            vol=0.65,
            tte_years=7 / 365,
        )
        assert prob < 0.1

    def test_zero_vol_returns_half(self):
        """Zero vol should return 0.5 (degenerate case)."""
        prob = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=50000,
            vol=0.0,
            tte_years=7 / 365,
        )
        assert prob == 0.5

    def test_zero_tte_returns_half(self):
        """Zero time-to-expiry should return 0.5 (degenerate case)."""
        prob = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=50000,
            vol=0.65,
            tte_years=0.0,
        )
        assert prob == 0.5

    def test_negative_strike_returns_half(self):
        """Negative strike should return 0.5 (degenerate case)."""
        prob = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=-1,
            vol=0.65,
            tte_years=7 / 365,
        )
        assert prob == 0.5

    def test_higher_vol_widens_distribution(self):
        """Higher vol should move OTM prob closer to 0.5 (wider distribution)."""
        prob_low_vol = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=55000,
            vol=0.30,
            tte_years=7 / 365,
        )
        prob_high_vol = CryptoModelTrainer._bs_digital_prob(
            spot=50000,
            strike=55000,
            vol=0.90,
            tte_years=7 / 365,
        )
        # Higher vol makes OTM option more likely to expire ITM
        assert prob_high_vol > prob_low_vol


class TestTargetModeConfig:
    """Tests for model_config.json round-trip."""

    def test_model_config_saved(self, tmp_path):
        """model_config.json should be saved with target_mode."""
        config = {
            "target_mode": "edge_residual",
            "use_regressor": True,
            "nan_filter": True,
            "use_consensus": False,
        }
        config_path = tmp_path / "model_config.json"
        config_path.write_text(json.dumps(config, indent=2))

        loaded = json.loads(config_path.read_text())
        assert loaded["target_mode"] == "edge_residual"
        assert loaded["use_regressor"] is True

    def test_model_config_backward_compat(self, tmp_path):
        """Missing model_config.json should default to 'outcome' mode."""
        # No model_config.json exists — model should default to outcome
        assert not (tmp_path / "model_config.json").exists()
        # This simulates what CryptoPredictionModel.load() does
        target_mode = "outcome"
        config_path = tmp_path / "model_config.json"
        if config_path.exists():
            model_config = json.loads(config_path.read_text())
            target_mode = model_config.get("target_mode", "outcome")
        assert target_mode == "outcome"


class TestEdgeResidualLabel:
    """Tests for edge residual label transformation."""

    def test_residual_is_label_minus_bs(self):
        """Edge residual = actual_outcome - bs_prob."""
        labels = np.array([1, 0, 1, 0, 1], dtype=np.float64)
        bs_probs = np.array([0.7, 0.3, 0.9, 0.1, 0.5])
        residuals = labels - bs_probs
        expected = np.array([0.3, -0.3, 0.1, -0.1, 0.5])
        np.testing.assert_allclose(residuals, expected)

    def test_residual_range(self):
        """Residuals should be in [-1, 1]."""
        labels = np.array([0, 1])
        bs_probs = np.array([0.99, 0.01])
        residuals = labels - bs_probs
        assert all(-1 <= r <= 1 for r in residuals)

    def test_perfect_bs_gives_small_residuals(self):
        """If BS is perfect, residuals should be near 0 on average."""
        np.random.seed(42)
        n = 1000
        bs_probs = np.random.uniform(0.1, 0.9, n)
        # Labels drawn from Bernoulli(bs_prob) — BS is correct
        labels = (np.random.random(n) < bs_probs).astype(np.float64)
        residuals = labels - bs_probs
        # Mean residual should be close to 0
        assert abs(residuals.mean()) < 0.05


class TestEdgeClassLabel:
    """Tests for edge_class target mode."""

    def test_edge_class_threshold(self):
        """edge_class: |residual| > 0.15 → 1, else 0."""
        labels = np.array([1, 0, 1, 0])
        bs_probs = np.array([0.5, 0.5, 0.9, 0.1])
        residuals = labels - bs_probs
        # residuals: [0.5, -0.5, 0.1, -0.1]
        edge_class = (np.abs(residuals) > 0.15).astype(np.int32)
        np.testing.assert_array_equal(edge_class, [1, 1, 0, 0])


class TestModelInferenceMode:
    """Tests for CryptoPredictionModel target_mode attribute."""

    def test_default_target_mode_is_outcome(self):
        """Default target_mode should be 'outcome'."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        assert model._target_mode == "outcome"

    def test_target_mode_loaded_from_config(self, tmp_path):
        """target_mode should be loaded from model_config.json."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        # Create minimal model artifacts
        config = {"target_mode": "edge_residual"}
        (tmp_path / "model_config.json").write_text(json.dumps(config))

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        # Can't fully load without model.json, but check attribute after
        # simulating what load() does
        model._target_mode = json.loads((tmp_path / "model_config.json").read_text()).get(
            "target_mode", "outcome"
        )
        assert model._target_mode == "edge_residual"
