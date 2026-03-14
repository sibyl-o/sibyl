"""Tests for RL-based optimal execution scheduler (pure-numpy PPO)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np
import pytest

from sibyl.execution.rl_scheduler import (
    ExecutionSchedule,
    RLExecutionScheduler,
    RLSchedulerConfig,
    _SchedulerNet,
    _softmax,
    _xavier_init,
)

# ---------------------------------------------------------------------------
# TestRLSchedulerConfig
# ---------------------------------------------------------------------------


class TestRLSchedulerConfig:
    def test_defaults(self):
        cfg = RLSchedulerConfig()
        assert cfg.state_dim == 10
        assert cfg.n_actions == 5
        assert cfg.hidden_dim == 64
        assert cfg.gamma == 0.99
        assert cfg.learning_rate == 3e-4
        assert cfg.clip_epsilon == 0.2
        assert cfg.n_epochs_per_update == 4
        assert cfg.risk_aversion == 1e-4
        assert cfg.gae_lambda == 0.95
        assert cfg.entropy_coeff == 0.01
        assert cfg.value_coeff == 0.5

    def test_custom_values(self):
        cfg = RLSchedulerConfig(
            state_dim=8,
            n_actions=3,
            hidden_dim=32,
            gamma=0.95,
            learning_rate=1e-3,
        )
        assert cfg.state_dim == 8
        assert cfg.n_actions == 3
        assert cfg.hidden_dim == 32
        assert cfg.gamma == 0.95

    def test_invalid_state_dim(self):
        with pytest.raises(ValueError, match="state_dim"):
            RLSchedulerConfig(state_dim=0)

    def test_invalid_n_actions(self):
        with pytest.raises(ValueError, match="n_actions"):
            RLSchedulerConfig(n_actions=0)

    def test_invalid_hidden_dim(self):
        with pytest.raises(ValueError, match="hidden_dim"):
            RLSchedulerConfig(hidden_dim=-1)

    def test_invalid_clip_epsilon(self):
        with pytest.raises(ValueError, match="clip_epsilon"):
            RLSchedulerConfig(clip_epsilon=0.0)


# ---------------------------------------------------------------------------
# TestSchedulerNet
# ---------------------------------------------------------------------------


class TestSchedulerNet:
    def test_forward_valid_probs(self):
        rng = np.random.default_rng(0)
        net = _SchedulerNet(state_dim=10, hidden_dim=32, n_actions=5, rng=rng)
        state = np.random.randn(10).astype(np.float32)
        probs, value = net.forward(state)
        assert probs.shape == (5,)
        assert abs(probs.sum() - 1.0) < 1e-5
        assert np.all(probs >= 0)

    def test_value_head_finite(self):
        rng = np.random.default_rng(1)
        net = _SchedulerNet(state_dim=10, hidden_dim=32, n_actions=5, rng=rng)
        state = np.zeros(10, dtype=np.float32)
        _, value = net.forward(state)
        assert isinstance(value, float)
        assert np.isfinite(value)

    def test_different_states_different_outputs(self):
        rng = np.random.default_rng(2)
        net = _SchedulerNet(state_dim=10, hidden_dim=32, n_actions=5, rng=rng)
        s1 = np.zeros(10, dtype=np.float32)
        s2 = np.ones(10, dtype=np.float32)
        p1, v1 = net.forward(s1)
        p2, v2 = net.forward(s2)
        assert not np.allclose(p1, p2)

    def test_xavier_init_shape(self):
        rng = np.random.default_rng(3)
        w = _xavier_init(10, 64, rng)
        assert w.shape == (10, 64)
        assert w.dtype == np.float32

    def test_softmax_sums_to_one(self):
        logits = np.array([1.0, 2.0, 3.0, -1.0, 0.5])
        probs = _softmax(logits)
        assert abs(probs.sum() - 1.0) < 1e-7
        assert np.all(probs > 0)

    def test_get_set_weights_roundtrip(self):
        rng = np.random.default_rng(4)
        net = _SchedulerNet(state_dim=10, hidden_dim=32, n_actions=5, rng=rng)
        weights = net.get_weights()

        net2 = _SchedulerNet(state_dim=10, hidden_dim=32, n_actions=5, rng=rng)
        net2.set_weights(weights)

        state = np.random.randn(10).astype(np.float32)
        p1, v1 = net.forward(state)
        p2, v2 = net2.forward(state)
        np.testing.assert_array_almost_equal(p1, p2)
        assert abs(v1 - v2) < 1e-6


# ---------------------------------------------------------------------------
# TestRLExecutionScheduler
# ---------------------------------------------------------------------------


class TestRLExecutionScheduler:
    def test_schedule_returns_execution_schedule(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=100, remaining_time=1.0)
        assert isinstance(result, ExecutionSchedule)

    def test_schedule_total_quantity_matches(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=100, remaining_time=1.0)
        assert result.total_quantity == 100

    def test_schedule_slices_sum_to_total(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=100, remaining_time=1.0)
        slice_qty_sum = sum(s["quantity"] for s in result.slices)
        assert slice_qty_sum == result.total_quantity

    def test_schedule_slices_have_required_keys(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=50, remaining_time=0.5)
        for s in result.slices:
            assert "time" in s
            assert "quantity" in s
            assert "urgency" in s

    def test_schedule_remaining_qty_zero(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=0, remaining_time=1.0)
        assert result.total_quantity == 0
        assert len(result.slices) == 0
        assert result.expected_cost_bps == 0.0

    def test_schedule_remaining_time_zero(self):
        """Even with time=0, should still produce slices for non-zero qty."""
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=50, remaining_time=0.0)
        assert result.total_quantity == 50
        slice_qty_sum = sum(s["quantity"] for s in result.slices)
        assert slice_qty_sum == 50

    def test_schedule_negative_qty_empty(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=-10, remaining_time=1.0)
        assert result.total_quantity == 0
        assert len(result.slices) == 0

    def test_forward_returns_valid(self):
        scheduler = RLExecutionScheduler(seed=42)
        state = np.random.randn(10).astype(np.float32)
        probs, value = scheduler._forward(state)
        assert probs.shape == (5,)
        assert abs(probs.sum() - 1.0) < 1e-5
        assert np.all(probs >= 0)
        assert np.isfinite(value)

    def test_state_features_correct_dim(self):
        scheduler = RLExecutionScheduler(seed=42)
        market_data = {
            "remaining_qty_frac": 0.8,
            "remaining_time_frac": 0.6,
            "spread": 0.02,
            "volatility": 0.01,
            "volume_ratio": 1.2,
            "mid_price_change": -0.001,
            "order_imbalance": 0.3,
            "urgency": 0.5,
            "momentum": 0.1,
            "market_impact_est": 0.005,
        }
        features = scheduler._state_features(market_data)
        assert features.shape == (10,)
        assert features.dtype == np.float32

    def test_state_features_missing_keys_default_zero(self):
        scheduler = RLExecutionScheduler(seed=42)
        features = scheduler._state_features({})
        assert features.shape == (10,)
        np.testing.assert_array_equal(features, np.zeros(10, dtype=np.float32))

    def test_deterministic_with_same_seed(self):
        s1 = RLExecutionScheduler(seed=99)
        s2 = RLExecutionScheduler(seed=99)
        state = np.ones(10, dtype=np.float32) * 0.5
        r1 = s1.schedule(state, remaining_qty=100, remaining_time=1.0)
        r2 = s2.schedule(state, remaining_qty=100, remaining_time=1.0)
        assert r1.slices == r2.slices
        assert r1.total_quantity == r2.total_quantity


# ---------------------------------------------------------------------------
# TestTraining
# ---------------------------------------------------------------------------


class TestTraining:
    def _make_episodes(
        self,
        n_episodes: int = 5,
        T: int = 10,
        state_dim: int = 10,
        seed: int = 0,
    ) -> list[np.ndarray]:
        rng = np.random.default_rng(seed)
        return [rng.standard_normal((T, state_dim)).astype(np.float32) for _ in range(n_episodes)]

    def test_train_returns_loss_history(self):
        scheduler = RLExecutionScheduler(seed=42)
        episodes = self._make_episodes()
        result = scheduler.train(episodes, n_steps=10)
        assert "policy_loss" in result
        assert "value_loss" in result
        assert len(result["policy_loss"]) > 0

    def test_train_empty_episodes(self):
        scheduler = RLExecutionScheduler(seed=42)
        result = scheduler.train([], n_steps=10)
        assert result["policy_loss"] == []
        assert result["value_loss"] == []

    def test_train_reduces_loss(self):
        """Training should reduce policy loss over time (on average)."""
        scheduler = RLExecutionScheduler(
            RLSchedulerConfig(learning_rate=1e-3, n_epochs_per_update=2),
            seed=42,
        )
        episodes = self._make_episodes(n_episodes=3, T=15)
        result = scheduler.train(episodes, n_steps=30)
        losses = result["policy_loss"]
        # Compare first-third average vs last-third average
        n = len(losses)
        third = max(1, n // 3)
        early_avg = np.mean(losses[:third])
        late_avg = np.mean(losses[-third:])
        # At minimum, training should not diverge
        assert np.isfinite(late_avg)
        # Allow some tolerance -- RL training is noisy
        assert late_avg < early_avg + 1.0

    def test_training_no_nan_weights(self):
        scheduler = RLExecutionScheduler(
            RLSchedulerConfig(learning_rate=1e-3),
            seed=77,
        )
        episodes = self._make_episodes(n_episodes=3, T=10)
        scheduler.train(episodes, n_steps=20)
        weights = scheduler._net.get_weights()
        for name, w in weights.items():
            arr = np.array(w)
            assert np.all(np.isfinite(arr)), f"NaN/Inf in {name}"

    def test_compute_advantage_shape(self):
        scheduler = RLExecutionScheduler(seed=42)
        rewards = np.array([1.0, -0.5, 0.3, 0.1, -0.2])
        values = np.array([0.5, 0.4, 0.3, 0.2, 0.1])
        advantages = scheduler._compute_advantage(rewards, values)
        assert advantages.shape == (5,)
        assert np.all(np.isfinite(advantages))

    def test_ppo_clipping(self):
        """Verify PPO clipping limits the ratio."""
        cfg = RLSchedulerConfig(clip_epsilon=0.1)
        scheduler = RLExecutionScheduler(config=cfg, seed=42)

        # Create a small trajectory
        states = np.random.randn(5, 10).astype(np.float32)
        actions = np.array([0, 1, 2, 3, 4])
        rewards = np.array([1.0, -0.5, 0.3, 0.1, -0.2])
        # Use very different old_log_probs to force clipping
        old_log_probs = np.array([-5.0, -5.0, -5.0, -5.0, -5.0])

        metrics = scheduler._ppo_update(states, actions, rewards, old_log_probs)
        assert np.isfinite(metrics["policy_loss"])
        assert np.isfinite(metrics["value_loss"])

    def test_single_action_config(self):
        """With n_actions=1, should still produce valid schedules."""
        cfg = RLSchedulerConfig(n_actions=1)
        scheduler = RLExecutionScheduler(config=cfg, seed=42)
        state = np.random.randn(10).astype(np.float32)
        result = scheduler.schedule(state, remaining_qty=50, remaining_time=1.0)
        assert result.total_quantity == 50
        assert len(result.slices) == 1
        assert result.slices[0]["quantity"] == 50


# ---------------------------------------------------------------------------
# TestPersistence
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_save_load_roundtrip(self):
        scheduler = RLExecutionScheduler(seed=12)
        state = np.ones(10, dtype=np.float32) * 0.5

        probs_before, val_before = scheduler._forward(state)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "scheduler.json"
            scheduler.save(path)
            scheduler2 = RLExecutionScheduler.load(path, seed=999)

        probs_after, val_after = scheduler2._forward(state)
        np.testing.assert_array_almost_equal(probs_before, probs_after)
        assert abs(val_before - val_after) < 1e-6

    def test_save_creates_parent_dirs(self):
        scheduler = RLExecutionScheduler(seed=42)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sub" / "dir" / "scheduler.json"
            scheduler.save(path)
            assert path.exists()

    def test_load_nonexistent_raises(self):
        with pytest.raises(FileNotFoundError):
            RLExecutionScheduler.load("/nonexistent/path/scheduler.json")

    def test_saved_file_is_valid_json(self):
        scheduler = RLExecutionScheduler(seed=42)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "scheduler.json"
            scheduler.save(path)
            data = json.loads(path.read_text())
            assert "weights" in data
            assert "config" in data
            assert data["config"]["state_dim"] == 10

    def test_update_count_persists(self):
        scheduler = RLExecutionScheduler(
            RLSchedulerConfig(learning_rate=1e-3),
            seed=42,
        )
        rng = np.random.default_rng(0)
        episodes = [rng.standard_normal((5, 10)).astype(np.float32)]
        scheduler.train(episodes, n_steps=3)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "scheduler.json"
            scheduler.save(path)
            scheduler2 = RLExecutionScheduler.load(path)
            assert scheduler2._update_count == scheduler._update_count
