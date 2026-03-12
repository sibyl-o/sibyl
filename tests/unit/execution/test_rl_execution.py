"""Tests for RL execution agent (pure-numpy PPO)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np
import pytest

from sibyl.execution.rl_execution import (
    ExecutionAction,
    ExecutionReward,
    ExecutionState,
    RLExecutionAgent,
    RLExecutionConfig,
    _ACTION_MAP,
    _PolicyValueNet,
    _softmax,
    _xavier_init,
    compute_reward,
)


# ---------------------------------------------------------------------------
# TestRLExecutionConfig
# ---------------------------------------------------------------------------


class TestRLExecutionConfig:
    def test_defaults(self):
        cfg = RLExecutionConfig()
        assert cfg.enabled is False
        assert cfg.learning_rate == 3e-4
        assert cfg.gamma == 0.99
        assert cfg.clip_epsilon == 0.2
        assert cfg.update_every_n_fills == 20
        assert cfg.state_dim == 7
        assert cfg.n_actions == 9
        assert cfg.hidden_dim == 32
        assert cfg.aggression_bounds == (0.0, 1.0)
        assert cfg.model_path == ""

    def test_custom_values(self):
        cfg = RLExecutionConfig(
            enabled=True,
            learning_rate=1e-3,
            gamma=0.95,
            hidden_dim=64,
        )
        assert cfg.enabled is True
        assert cfg.learning_rate == 1e-3
        assert cfg.gamma == 0.95
        assert cfg.hidden_dim == 64

    def test_invalid_state_dim(self):
        with pytest.raises(ValueError, match="state_dim"):
            RLExecutionConfig(state_dim=0)

    def test_invalid_n_actions(self):
        with pytest.raises(ValueError, match="n_actions"):
            RLExecutionConfig(n_actions=0)

    def test_invalid_hidden_dim(self):
        with pytest.raises(ValueError, match="hidden_dim"):
            RLExecutionConfig(hidden_dim=-1)

    def test_invalid_aggression_bounds(self):
        with pytest.raises(ValueError, match="aggression_bounds"):
            RLExecutionConfig(aggression_bounds=(1.0, 0.0))

    def test_invalid_clip_epsilon(self):
        with pytest.raises(ValueError, match="clip_epsilon"):
            RLExecutionConfig(clip_epsilon=0.0)

    def test_invalid_update_every(self):
        with pytest.raises(ValueError, match="update_every_n_fills"):
            RLExecutionConfig(update_every_n_fills=0)


# ---------------------------------------------------------------------------
# TestExecutionState
# ---------------------------------------------------------------------------


class TestExecutionState:
    def test_defaults_are_zero(self):
        s = ExecutionState()
        arr = s.to_array()
        assert arr.shape == (7,)
        assert arr.dtype == np.float32
        np.testing.assert_array_equal(arr, np.zeros(7, dtype=np.float32))

    def test_custom_values(self):
        s = ExecutionState(
            spread_bps=5.0,
            book_depth=0.8,
            volatility=0.02,
            time_of_day=0.5,
            fill_rate_ema=0.7,
            edge_ratio=1.5,
            urgency=0.3,
        )
        arr = s.to_array()
        assert arr[0] == pytest.approx(5.0)
        assert arr[1] == pytest.approx(0.8)
        assert arr[6] == pytest.approx(0.3)

    def test_frozen(self):
        s = ExecutionState(spread_bps=1.0)
        with pytest.raises(AttributeError):
            s.spread_bps = 2.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestExecutionAction
# ---------------------------------------------------------------------------


class TestExecutionAction:
    def test_construction(self):
        a = ExecutionAction(aggression=0.5, order_type="limit", action_index=3)
        assert a.aggression == 0.5
        assert a.order_type == "limit"
        assert a.size_fraction == 1.0
        assert a.action_index == 3

    def test_action_map_has_9_entries(self):
        assert len(_ACTION_MAP) == 9

    def test_action_map_covers_all_combos(self):
        aggression_vals = {agg for agg, _ in _ACTION_MAP}
        order_type_vals = {ot for _, ot in _ACTION_MAP}
        assert aggression_vals == {0.2, 0.5, 0.9}
        assert order_type_vals == {"limit", "ioc", "market"}

    def test_frozen(self):
        a = ExecutionAction(aggression=0.5, order_type="limit")
        with pytest.raises(AttributeError):
            a.aggression = 0.9  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestPolicyNetwork
# ---------------------------------------------------------------------------


class TestPolicyNetwork:
    def test_forward_produces_valid_probs(self):
        rng = np.random.default_rng(0)
        net = _PolicyValueNet(state_dim=7, hidden_dim=16, n_actions=9, rng=rng)
        state = np.random.randn(7).astype(np.float32)
        probs, value = net.forward(state)
        assert probs.shape == (9,)
        assert abs(probs.sum() - 1.0) < 1e-5
        assert np.all(probs >= 0)

    def test_value_head_produces_scalar(self):
        rng = np.random.default_rng(1)
        net = _PolicyValueNet(state_dim=7, hidden_dim=16, n_actions=9, rng=rng)
        state = np.zeros(7, dtype=np.float32)
        _, value = net.forward(state)
        assert isinstance(value, float)

    def test_different_states_different_outputs(self):
        rng = np.random.default_rng(2)
        net = _PolicyValueNet(state_dim=7, hidden_dim=16, n_actions=9, rng=rng)
        s1 = np.zeros(7, dtype=np.float32)
        s2 = np.ones(7, dtype=np.float32)
        p1, v1 = net.forward(s1)
        p2, v2 = net.forward(s2)
        assert not np.allclose(p1, p2)

    def test_xavier_init_shape(self):
        rng = np.random.default_rng(3)
        w = _xavier_init(7, 32, rng)
        assert w.shape == (7, 32)
        assert w.dtype == np.float32

    def test_softmax_sums_to_one(self):
        logits = np.array([1.0, 2.0, 3.0, -1.0])
        probs = _softmax(logits)
        assert abs(probs.sum() - 1.0) < 1e-7
        assert np.all(probs > 0)

    def test_softmax_extreme_values(self):
        logits = np.array([1000.0, -1000.0, 0.0])
        probs = _softmax(logits)
        assert abs(probs.sum() - 1.0) < 1e-6
        assert probs[0] > 0.99

    def test_get_set_weights_roundtrip(self):
        rng = np.random.default_rng(4)
        net = _PolicyValueNet(state_dim=7, hidden_dim=16, n_actions=9, rng=rng)
        weights = net.get_weights()

        net2 = _PolicyValueNet(state_dim=7, hidden_dim=16, n_actions=9, rng=rng)
        net2.set_weights(weights)

        state = np.random.randn(7).astype(np.float32)
        p1, v1 = net.forward(state)
        p2, v2 = net2.forward(state)
        np.testing.assert_array_almost_equal(p1, p2)
        assert abs(v1 - v2) < 1e-6


# ---------------------------------------------------------------------------
# TestRLExecutionAgent
# ---------------------------------------------------------------------------


class TestRLExecutionAgent:
    def _make_state(self, **kwargs: float) -> ExecutionState:
        defaults = dict(
            spread_bps=5.0,
            book_depth=0.5,
            volatility=0.01,
            time_of_day=0.5,
            fill_rate_ema=0.6,
            edge_ratio=1.2,
            urgency=0.3,
        )
        defaults.update(kwargs)
        return ExecutionState(**defaults)

    def test_select_action_returns_valid_action(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        state = self._make_state()
        action = agent.select_action(state)
        assert isinstance(action, ExecutionAction)
        assert action.order_type in ("limit", "ioc", "market")
        assert 0.0 <= action.aggression <= 1.0
        assert action.size_fraction == 1.0
        assert 0 <= action.action_index < 9

    def test_deterministic_action(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True), seed=99)
        state = self._make_state()
        a1 = agent.select_action(state, deterministic=True)
        a2 = agent.select_action(state, deterministic=True)
        assert a1.action_index == a2.action_index

    def test_stochastic_action_varies(self):
        """Over many draws, stochastic selection should visit multiple actions."""
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True), seed=0)
        state = self._make_state()
        indices = {agent.select_action(state).action_index for _ in range(200)}
        assert len(indices) > 1

    def test_record_outcome_adds_to_buffer(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        state = self._make_state()
        action = agent.select_action(state)
        reward = ExecutionReward(fill_achieved=True, price_improvement_bps=2.0)
        agent.record_outcome(state, action, reward)
        assert len(agent._buffer) == 1

    def test_buffer_eviction(self):
        cfg = RLExecutionConfig(enabled=True, max_buffer_size=5)
        agent = RLExecutionAgent(cfg)
        state = self._make_state()
        for _ in range(10):
            action = agent.select_action(state)
            reward = ExecutionReward(fill_achieved=True)
            agent.record_outcome(state, action, reward)
        assert len(agent._buffer) <= 5

    def test_all_zero_state(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        state = ExecutionState()
        action = agent.select_action(state)
        assert isinstance(action, ExecutionAction)

    def test_extreme_state_values(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        state = ExecutionState(
            spread_bps=1000.0,
            book_depth=100.0,
            volatility=10.0,
            time_of_day=1.0,
            fill_rate_ema=1.0,
            edge_ratio=50.0,
            urgency=1.0,
        )
        action = agent.select_action(state)
        assert isinstance(action, ExecutionAction)

    def test_aggression_bounds_clamping(self):
        cfg = RLExecutionConfig(enabled=True, aggression_bounds=(0.3, 0.7))
        agent = RLExecutionAgent(cfg)
        state = self._make_state()
        for _ in range(50):
            action = agent.select_action(state)
            assert 0.3 <= action.aggression <= 0.7


# ---------------------------------------------------------------------------
# TestTrainingLoop
# ---------------------------------------------------------------------------


class TestTrainingLoop:
    def _fill_buffer(self, agent: RLExecutionAgent, n: int = 25) -> None:
        """Add *n* transitions with varied rewards."""
        rng = np.random.default_rng(123)
        for i in range(n):
            state = ExecutionState(
                spread_bps=float(rng.uniform(1, 20)),
                book_depth=float(rng.uniform(0, 1)),
                volatility=float(rng.uniform(0, 0.1)),
                time_of_day=float(rng.uniform(0, 1)),
                fill_rate_ema=float(rng.uniform(0, 1)),
                edge_ratio=float(rng.uniform(0, 3)),
                urgency=float(rng.uniform(0, 1)),
            )
            action = agent.select_action(state)
            reward = ExecutionReward(
                fill_achieved=bool(rng.random() > 0.3),
                price_improvement_bps=float(rng.uniform(-5, 10)),
                slippage_bps=float(rng.uniform(0, 5)),
                time_to_fill_seconds=float(rng.uniform(0, 120)),
            )
            agent.record_outcome(state, action, reward)

    def test_update_returns_metrics(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        self._fill_buffer(agent, 25)
        metrics = agent.update()
        assert "policy_loss" in metrics
        assert "value_loss" in metrics
        assert "entropy" in metrics
        assert "update_count" in metrics
        assert metrics["update_count"] == 1
        assert metrics["buffer_size"] == 0  # cleared after update

    def test_empty_buffer_update_noop(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        metrics = agent.update()
        assert metrics["policy_loss"] == 0.0
        assert metrics["update_count"] == 0

    def test_single_transition_update_noop(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        state = ExecutionState(spread_bps=5.0)
        action = agent.select_action(state)
        agent.record_outcome(state, action, ExecutionReward(fill_achieved=True))
        metrics = agent.update()
        # With only 1 transition, should still return gracefully
        assert metrics["update_count"] == 0

    def test_multiple_updates_increment_counter(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        self._fill_buffer(agent, 10)
        m1 = agent.update()
        assert m1["update_count"] == 1

        self._fill_buffer(agent, 10)
        m2 = agent.update()
        assert m2["update_count"] == 2

    def test_update_clears_buffer(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        self._fill_buffer(agent, 10)
        assert len(agent._buffer) == 10
        agent.update()
        assert len(agent._buffer) == 0

    def test_training_does_not_produce_nan(self):
        """Run several updates and verify no NaN in network weights."""
        agent = RLExecutionAgent(
            RLExecutionConfig(enabled=True, learning_rate=1e-3),
            seed=77,
        )
        for _ in range(5):
            self._fill_buffer(agent, 20)
            metrics = agent.update()
            assert not np.isnan(metrics["policy_loss"])
            assert not np.isnan(metrics["value_loss"])
        # Check all weights are finite
        weights = agent._net.get_weights()
        for name, w in weights.items():
            arr = np.array(w)
            assert np.all(np.isfinite(arr)), f"NaN/Inf in {name}"

    def test_reward_signal_affects_policy(self):
        """Agent trained with constant positive reward for action 0
        should increase probability of action 0."""
        cfg = RLExecutionConfig(enabled=True, learning_rate=1e-2, hidden_dim=16)
        agent = RLExecutionAgent(cfg, seed=42)

        state = ExecutionState(
            spread_bps=5.0,
            book_depth=0.5,
            volatility=0.01,
            time_of_day=0.5,
            fill_rate_ema=0.6,
            edge_ratio=1.2,
            urgency=0.3,
        )

        # Get initial probability for action 0
        s_arr = state.to_array()
        probs_before, _ = agent._net.forward(s_arr)
        p0_before = float(probs_before[0])

        # Train: always reward action 0 highly
        for _ in range(10):
            for _ in range(20):
                action = ExecutionAction(
                    aggression=0.2,
                    order_type="limit",
                    size_fraction=1.0,
                    action_index=0,
                )
                reward = ExecutionReward(
                    fill_achieved=True,
                    price_improvement_bps=10.0,
                    slippage_bps=0.0,
                    time_to_fill_seconds=1.0,
                )
                agent.record_outcome(state, action, reward)
            agent.update()

        probs_after, _ = agent._net.forward(s_arr)
        p0_after = float(probs_after[0])

        # After many positive-reward updates, action 0's prob should increase
        assert p0_after > p0_before


# ---------------------------------------------------------------------------
# TestPersistence
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_save_load_roundtrip(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True), seed=12)
        state = ExecutionState(spread_bps=3.0, book_depth=0.7)
        a_before = agent.select_action(state, deterministic=True)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "agent.json"
            agent.save(path)

            agent2 = RLExecutionAgent(RLExecutionConfig(enabled=True), seed=999)
            agent2.load(path)

        a_after = agent2.select_action(state, deterministic=True)
        assert a_before.action_index == a_after.action_index

    def test_save_creates_parent_dirs(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sub" / "dir" / "agent.json"
            agent.save(path)
            assert path.exists()

    def test_load_nonexistent_raises(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        with pytest.raises(FileNotFoundError):
            agent.load("/nonexistent/path/agent.json")

    def test_saved_file_is_valid_json(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "agent.json"
            agent.save(path)
            data = json.loads(path.read_text())
            assert "weights" in data
            assert "config" in data
            assert data["config"]["state_dim"] == 7

    def test_update_count_persists(self):
        agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
        # Run a few updates
        rng = np.random.default_rng(0)
        for _ in range(5):
            state = ExecutionState(spread_bps=float(rng.uniform(1, 10)))
            action = agent.select_action(state)
            agent.record_outcome(
                state,
                action,
                ExecutionReward(fill_achieved=True, price_improvement_bps=2.0),
            )
        for _ in range(5):
            state = ExecutionState(spread_bps=float(rng.uniform(1, 10)))
            action = agent.select_action(state)
            agent.record_outcome(
                state,
                action,
                ExecutionReward(fill_achieved=True, price_improvement_bps=2.0),
            )
        agent.update()

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "agent.json"
            agent.save(path)
            agent2 = RLExecutionAgent(RLExecutionConfig(enabled=True))
            agent2.load(path)
            assert agent2._update_count == agent._update_count


# ---------------------------------------------------------------------------
# TestComputeReward
# ---------------------------------------------------------------------------


class TestComputeReward:
    def test_fill_reward(self):
        r = compute_reward(ExecutionReward(fill_achieved=True))
        assert r == pytest.approx(1.0)

    def test_no_fill_reward(self):
        r = compute_reward(ExecutionReward(fill_achieved=False))
        assert r == pytest.approx(0.0)

    def test_price_improvement(self):
        r = compute_reward(
            ExecutionReward(
                fill_achieved=True,
                price_improvement_bps=10.0,
            )
        )
        assert r > 1.0  # fill bonus + improvement bonus

    def test_slippage_penalty(self):
        r = compute_reward(
            ExecutionReward(
                fill_achieved=True,
                slippage_bps=10.0,
            )
        )
        assert r < 1.0  # fill bonus minus slippage penalty

    def test_time_penalty_capped(self):
        # 120s > 60s, so penalty is capped at 0.1
        r1 = compute_reward(
            ExecutionReward(
                fill_achieved=True,
                time_to_fill_seconds=120.0,
            )
        )
        r2 = compute_reward(
            ExecutionReward(
                fill_achieved=True,
                time_to_fill_seconds=600.0,
            )
        )
        assert r1 == pytest.approx(r2)

    def test_combined_reward(self):
        r = compute_reward(
            ExecutionReward(
                fill_achieved=True,
                price_improvement_bps=5.0,
                slippage_bps=2.0,
                time_to_fill_seconds=30.0,
            )
        )
        expected = 1.0 + 0.5 * 5.0 / 10.0 - 0.3 * 2.0 / 10.0 - 0.1 * (30.0 / 60.0)
        assert r == pytest.approx(expected)
