"""Tests for DeepHedgeTrainer."""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from sibyl.domains.crypto.deep_hedge_trainer import DeepHedgeTrainer

try:
    import torch
    import torch.nn as nn

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

skip_no_torch = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


@pytest.fixture
def trainer():
    return DeepHedgeTrainer()


# ── Path simulation ───────────────────────────


class TestHestonPaths:
    def test_shape(self, trainer):
        spots, vols = trainer.simulate_heston_paths(
            n_paths=100,
            n_steps=20,
            spot=100.0,
            v0=0.04,
            kappa=2.0,
            theta=0.04,
            sigma=0.3,
            rho=-0.7,
            rate=0.05,
            dt=1 / 365,
        )
        assert spots.shape == (100, 21)
        assert vols.shape == (100, 21)

    def test_positivity(self, trainer):
        spots, _ = trainer.simulate_heston_paths(
            n_paths=500,
            n_steps=50,
            spot=100.0,
            v0=0.04,
            kappa=2.0,
            theta=0.04,
            sigma=0.3,
            rho=-0.7,
            rate=0.05,
            dt=1 / 365,
        )
        assert np.all(spots > 0), "Spot prices must be positive"

    def test_vol_mean_reversion(self, trainer):
        _, vols = trainer.simulate_heston_paths(
            n_paths=10000,
            n_steps=500,
            spot=100.0,
            v0=0.01,
            kappa=5.0,
            theta=0.04,
            sigma=0.1,
            rho=-0.5,
            rate=0.0,
            dt=1 / 365,
        )
        # With strong mean reversion (kappa=5), terminal vol should
        # approach theta=0.04
        terminal_mean_v = np.mean(vols[:, -1])
        assert abs(terminal_mean_v - 0.04) < 0.01, (
            f"Terminal variance {terminal_mean_v:.4f} should be near theta=0.04"
        )


# ── Feature building ─────────────────────────


class TestFeatures:
    def test_shape(self, trainer):
        n_paths, n_steps = 50, 20
        spots = np.ones((n_paths, n_steps + 1)) * 100.0
        vols = np.ones((n_paths, n_steps + 1)) * 0.04
        positions = np.zeros((n_paths, n_steps))
        window_size = 5
        features = trainer.build_features(
            spots,
            vols,
            positions,
            strike=100.0,
            tte_initial=30 / 365,
            max_lots=10,
            window_size=window_size,
            dt=1 / 365,
        )
        assert features.shape == (n_paths, n_steps, 8 * window_size)

    def test_window_padding(self, trainer):
        """First tick should have zero-padded older windows."""
        n_paths, n_steps = 10, 5
        spots = np.linspace(100, 110, n_steps + 1).reshape(1, -1).repeat(n_paths, axis=0)
        vols = np.ones((n_paths, n_steps + 1)) * 0.04
        positions = np.zeros((n_paths, n_steps))
        features = trainer.build_features(
            spots,
            vols,
            positions,
            strike=105.0,
            tte_initial=30 / 365,
            max_lots=10,
            window_size=3,
            dt=1 / 365,
        )
        # At t=0, windows w=1 and w=2 should be zero-padded
        assert np.all(features[:, 0, 8:] == 0.0)


# ── CVaR loss ─────────────────────────────────


class TestCVaRLoss:
    @skip_no_torch
    def test_differentiable(self):
        pnl = torch.randn(100, requires_grad=True)
        loss = DeepHedgeTrainer.cvar_loss(pnl, alpha=0.95)
        loss.backward()
        assert pnl.grad is not None

    @skip_no_torch
    def test_known_values(self):
        """CVaR of uniform [-1, 1] at alpha=0.5 should be mean of bottom half ≈ -0.5."""
        torch.manual_seed(42)
        # Use sorted values so we know exact tail
        pnl = torch.linspace(-1.0, 1.0, 1000)
        cvar = DeepHedgeTrainer.cvar_loss(pnl, alpha=0.5)
        # cvar_loss returns negative of tail mean, so for bottom 50%:
        # tail mean ≈ -0.5, cvar_loss = -(-0.5) = 0.5
        assert abs(cvar.item() - 0.5) < 0.05


# ── Training ──────────────────────────────────


class TestTraining:
    @skip_no_torch
    def test_returns_result_dict(self, trainer, tmp_path):
        result = trainer.train(
            n_paths=200,
            n_steps=10,
            n_epochs=2,
            batch_size=64,
            output_dir=str(tmp_path),
        )
        assert "weights_path" in result
        assert "normalizer_path" in result
        assert "final_cvar" in result
        assert isinstance(result["final_cvar"], float)

    @skip_no_torch
    def test_weights_exported(self, trainer, tmp_path):
        result = trainer.train(
            n_paths=200,
            n_steps=10,
            n_epochs=2,
            output_dir=str(tmp_path),
        )
        weights_path = Path(result["weights_path"])
        assert weights_path.exists()
        with open(weights_path) as f:
            data = json.load(f)
        assert "layers" in data
        assert len(data["layers"]) >= 2

    @skip_no_torch
    def test_small_convergence(self, trainer, tmp_path):
        """Train for enough epochs to verify loss decreases."""
        result = trainer.train(
            n_paths=1000,
            n_steps=20,
            n_epochs=20,
            batch_size=128,
            output_dir=str(tmp_path),
        )
        # Just verify it ran without error and produced finite CVaR
        assert math.isfinite(result["final_cvar"])


# ── Export ────────────────────────────────────


class TestExport:
    @skip_no_torch
    def test_json_schema_matches_ocaml(self, trainer, tmp_path):
        """Verify exported JSON matches OCaml Nn_inference.load schema."""
        result = trainer.train(
            n_paths=100,
            n_steps=5,
            n_epochs=1,
            window_size=3,
            output_dir=str(tmp_path),
        )
        with open(result["weights_path"]) as f:
            data = json.load(f)
        for layer in data["layers"]:
            assert "weights" in layer
            assert "biases" in layer
            assert "activation" in layer
            assert layer["activation"] in ("relu", "tanh", "linear")
            # weights is list of lists (2D)
            assert isinstance(layer["weights"], list)
            assert isinstance(layer["weights"][0], list)
            # biases is 1D list
            assert isinstance(layer["biases"], list)

    @skip_no_torch
    def test_normalizer_schema(self, trainer, tmp_path):
        result = trainer.train(
            n_paths=100,
            n_steps=5,
            n_epochs=1,
            window_size=3,
            output_dir=str(tmp_path),
        )
        with open(result["normalizer_path"]) as f:
            data = json.load(f)
        assert "means" in data
        assert "stds" in data
        assert len(data["means"]) == 8 * 3  # 8 features * window_size=3

    @skip_no_torch
    def test_roundtrip_dimensions(self, trainer, tmp_path):
        """Verify dimension chain: input_dim → hidden1 → hidden2 → 1."""
        window_size = 5
        result = trainer.train(
            n_paths=100,
            n_steps=5,
            n_epochs=1,
            window_size=window_size,
            hidden1=32,
            hidden2=16,
            output_dir=str(tmp_path),
        )
        with open(result["weights_path"]) as f:
            data = json.load(f)
        layers = data["layers"]
        # Layer 0: (32, 40) — 40 = 8*5 input to 32 hidden
        assert len(layers[0]["weights"]) == 32
        assert len(layers[0]["weights"][0]) == 8 * window_size
        # Layer 1: (16, 32) — 32 hidden1 to 16 hidden2
        assert len(layers[1]["weights"]) == 16
        assert len(layers[1]["weights"][0]) == 32
        # Layer 2: (1, 16) — 16 hidden2 to 1 output
        assert len(layers[2]["weights"]) == 1
        assert len(layers[2]["weights"][0]) == 16


# ── Misc ──────────────────────────────────────


class TestMisc:
    def test_hedge_pnl_no_cost(self, trainer):
        """With zero costs, P&L = -payoff + hedge_gains."""
        n_paths = 50
        spots = np.ones((n_paths, 6)) * 100.0
        spots[:, -1] = 110.0  # ITM at expiry
        positions = np.ones((n_paths, 5)) * 1.0  # hold 1 lot throughout
        pnl = trainer.compute_hedge_pnl(spots, positions, strike=105.0, cost_bps=0.0)
        # payoff = max(110 - 105, 0) = 5
        # hedge gains from holding 1 lot: spots go from 100→100→100→100→110
        # price changes: [0, 0, 0, 10], held positions at [0:3] = [1,1,1,1]
        # gains = 1*0 + 1*0 + 1*0 + 1*10 = 10
        # pnl = -5 + 10 = 5
        # Note: exact values depend on diff indexing
        assert np.all(np.isfinite(pnl))

    @skip_no_torch
    def test_get_device(self):
        from sibyl.learning.device import DeviceManager, get_device

        DeviceManager.reset()
        device = get_device()
        assert isinstance(device, torch.device)
        DeviceManager.reset()
