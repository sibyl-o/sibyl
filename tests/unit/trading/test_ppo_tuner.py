"""Tests for PPO strategy tuner (trading/ppo_tuner.py)."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.trading.ppo_tuner import PPOStrategyTuner, PPOTunerConfig

# ---------------------------------------------------------------------------
# Helpers — lightweight stand-ins for PnLTracker / DrawdownMonitor
# ---------------------------------------------------------------------------


def _make_pnl_tracker(
    equity: int = 10_000,
    realized: int = 500,
    open_positions: int = 3,
    wins: int = 7,
    losses: int = 3,
    consecutive_losses: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        summary=lambda: {
            "total_equity_cents": equity,
            "realized_pnl_cents": realized,
            "open_positions": open_positions,
            "settlements_won": wins,
            "settlements_lost": losses,
        },
        _consecutive_losses=consecutive_losses,
    )


def _make_drawdown_monitor(max_dd: float = 0.05) -> SimpleNamespace:
    return SimpleNamespace(max_drawdown_pct=max_dd)


@dataclass
class _FakeDirectionalConfig:
    """Minimal stand-in for DirectionalConfig with mutable fields."""
    min_edge_cents: int = 5
    kelly_fraction_cap: float = 0.15


# ═══════════════════════════════════════════════════════════════════════════
# PPOTunerConfig
# ═══════════════════════════════════════════════════════════════════════════


class TestPPOTunerConfig:
    def test_defaults(self) -> None:
        cfg = PPOTunerConfig()
        assert cfg.enabled is False
        assert cfg.update_every_n_cycles == 50
        assert cfg.min_edge_floor == 3
        assert cfg.min_edge_ceiling == 15
        assert cfg.kelly_cap_floor == 0.05
        assert cfg.kelly_cap_ceiling == 0.25
        assert cfg.edge_step_cents == 1
        assert cfg.kelly_step == 0.02

    def test_custom_values(self) -> None:
        cfg = PPOTunerConfig(
            enabled=True,
            update_every_n_cycles=100,
            min_edge_floor=2,
            min_edge_ceiling=20,
        )
        assert cfg.enabled is True
        assert cfg.update_every_n_cycles == 100
        assert cfg.min_edge_floor == 2
        assert cfg.min_edge_ceiling == 20

    def test_bounds_ordering(self) -> None:
        """Floor must be <= ceiling for meaningful bounds."""
        cfg = PPOTunerConfig()
        assert cfg.min_edge_floor <= cfg.min_edge_ceiling
        assert cfg.kelly_cap_floor <= cfg.kelly_cap_ceiling


# ═══════════════════════════════════════════════════════════════════════════
# Observation building
# ═══════════════════════════════════════════════════════════════════════════


class TestObservation:
    def test_shape_and_dtype(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        obs = tuner.build_observation(_make_pnl_tracker(), _make_drawdown_monitor())
        assert obs.shape == (7,)
        assert obs.dtype == np.float32

    def test_values_normalized(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        obs = tuner.build_observation(
            _make_pnl_tracker(wins=7, losses=3, open_positions=5),
            _make_drawdown_monitor(max_dd=0.10),
            regime_state=2,
            avg_edge_cents=10.0,
        )
        # All values should be in [-1, 1]
        assert np.all(obs >= -1.0)
        assert np.all(obs <= 1.0)

    def test_win_rate_calculation(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        obs = tuner.build_observation(
            _make_pnl_tracker(wins=8, losses=2),
            _make_drawdown_monitor(),
        )
        # Win rate = 8/10 = 0.8
        assert abs(obs[0] - 0.8) < 1e-5

    def test_no_settlements_default(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        obs = tuner.build_observation(
            _make_pnl_tracker(wins=0, losses=0),
            _make_drawdown_monitor(),
        )
        # Default win rate when no settlements = 0.5
        assert abs(obs[0] - 0.5) < 1e-5

    def test_extreme_values_clipped(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        obs = tuner.build_observation(
            _make_pnl_tracker(
                equity=1,
                realized=100_000,
                open_positions=100,
                consecutive_losses=50,
            ),
            _make_drawdown_monitor(max_dd=5.0),
            avg_edge_cents=100.0,
        )
        assert np.all(obs >= -1.0)
        assert np.all(obs <= 1.0)

    def test_no_drawdown_monitor(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        obs = tuner.build_observation(
            _make_pnl_tracker(),
            None,  # No drawdown monitor
        )
        assert obs.shape == (7,)
        assert obs[2] == 0.0  # drawdown_pct defaults to 0


# ═══════════════════════════════════════════════════════════════════════════
# Safety clamping
# ═══════════════════════════════════════════════════════════════════════════


class TestSafetyClamping:
    def test_edge_floor(self) -> None:
        cfg = PPOTunerConfig(min_edge_floor=3, edge_step_cents=1)
        dc = _FakeDirectionalConfig(min_edge_cents=3)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        result = tuner._apply_action(2)  # decrease edge
        assert dc.min_edge_cents == 3  # stays at floor
        assert result["min_edge_delta"] == 0

    def test_edge_ceiling(self) -> None:
        cfg = PPOTunerConfig(min_edge_ceiling=15, edge_step_cents=1)
        dc = _FakeDirectionalConfig(min_edge_cents=15)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        tuner._apply_action(1)  # increase edge
        assert dc.min_edge_cents == 15  # stays at ceiling

    def test_kelly_floor(self) -> None:
        cfg = PPOTunerConfig(kelly_cap_floor=0.05, kelly_step=0.02)
        dc = _FakeDirectionalConfig(kelly_fraction_cap=0.05)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        tuner._apply_action(4)  # decrease kelly
        assert dc.kelly_fraction_cap == 0.05  # stays at floor

    def test_kelly_ceiling(self) -> None:
        cfg = PPOTunerConfig(kelly_cap_ceiling=0.25, kelly_step=0.02)
        dc = _FakeDirectionalConfig(kelly_fraction_cap=0.25)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        tuner._apply_action(3)  # increase kelly
        assert dc.kelly_fraction_cap == 0.25  # stays at ceiling

    def test_hold_action_no_change(self) -> None:
        cfg = PPOTunerConfig()
        dc = _FakeDirectionalConfig(min_edge_cents=7, kelly_fraction_cap=0.15)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        result = tuner._apply_action(0)  # hold
        assert dc.min_edge_cents == 7
        assert dc.kelly_fraction_cap == 0.15
        assert result["min_edge_delta"] == 0
        assert result["kelly_delta"] == 0.0

    def test_repeated_decrements_clamp(self) -> None:
        cfg = PPOTunerConfig(min_edge_floor=3, edge_step_cents=2)
        dc = _FakeDirectionalConfig(min_edge_cents=5)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        # First decrement: 5 -> 3
        tuner._apply_action(2)
        assert dc.min_edge_cents == 3
        # Second decrement: stays at 3
        tuner._apply_action(2)
        assert dc.min_edge_cents == 3


# ═══════════════════════════════════════════════════════════════════════════
# Action application
# ═══════════════════════════════════════════════════════════════════════════


class TestActionApplication:
    def test_increase_edge(self) -> None:
        cfg = PPOTunerConfig(edge_step_cents=2)
        dc = _FakeDirectionalConfig(min_edge_cents=5)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        result = tuner._apply_action(1)
        assert dc.min_edge_cents == 7
        assert result["min_edge_delta"] == 2

    def test_decrease_edge(self) -> None:
        cfg = PPOTunerConfig(edge_step_cents=1)
        dc = _FakeDirectionalConfig(min_edge_cents=8)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        result = tuner._apply_action(2)
        assert dc.min_edge_cents == 7
        assert result["min_edge_delta"] == -1

    def test_increase_kelly(self) -> None:
        cfg = PPOTunerConfig(kelly_step=0.03)
        dc = _FakeDirectionalConfig(kelly_fraction_cap=0.10)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        result = tuner._apply_action(3)
        assert abs(dc.kelly_fraction_cap - 0.13) < 1e-10
        assert abs(result["kelly_delta"] - 0.03) < 1e-10

    def test_decrease_kelly(self) -> None:
        cfg = PPOTunerConfig(kelly_step=0.02)
        dc = _FakeDirectionalConfig(kelly_fraction_cap=0.20)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)
        tuner._apply_action(4)
        assert abs(dc.kelly_fraction_cap - 0.18) < 1e-10

    def test_no_config_skips(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig(), strategy_config=None)
        result = tuner._apply_action(1)
        assert result["skipped"] is True


# ═══════════════════════════════════════════════════════════════════════════
# TradingEnv
# ═══════════════════════════════════════════════════════════════════════════


class TestTradingEnv:
    @pytest.fixture(autouse=True)
    def _skip_no_sb3(self) -> None:
        pytest.importorskip("gymnasium")
        pytest.importorskip("stable_baselines3")

    def _sample_replay(self, n: int = 20) -> list[dict]:
        return [
            {
                "win_rate_7d": 0.5 + 0.01 * i,
                "daily_pnl_pct": 0.001 * i,
                "drawdown_pct": 0.0,
                "position_count": 2,
                "regime_state": 1,
                "avg_edge_cents": 5,
                "consecutive_losses": 0,
                "pnl_cents": 10.0 * (1 if i % 2 == 0 else -1),
            }
            for i in range(n)
        ]

    def test_creation(self) -> None:
        from sibyl.trading.ppo_tuner import TradingEnv

        env = TradingEnv(self._sample_replay())
        assert env.observation_space.shape == (7,)
        assert env.action_space.n == 5

    def test_reset(self) -> None:
        from sibyl.trading.ppo_tuner import TradingEnv

        env = TradingEnv(self._sample_replay())
        obs, info = env.reset()
        assert obs.shape == (7,)
        assert isinstance(info, dict)

    def test_step(self) -> None:
        from sibyl.trading.ppo_tuner import TradingEnv

        env = TradingEnv(self._sample_replay())
        env.reset()
        obs, reward, terminated, truncated, info = env.step(0)
        assert obs.shape == (7,)
        assert isinstance(reward, float)
        assert terminated is False

    def test_episode_terminates(self) -> None:
        from sibyl.trading.ppo_tuner import TradingEnv

        data = self._sample_replay(5)
        env = TradingEnv(data)
        env.reset()
        terminated = False
        for _ in range(10):
            _, _, terminated, _, _ = env.step(0)
            if terminated:
                break
        assert terminated is True

    def test_reward_is_delta_sharpe(self) -> None:
        from sibyl.trading.ppo_tuner import TradingEnv

        data = self._sample_replay(10)
        env = TradingEnv(data)
        env.reset()
        rewards = []
        for _ in range(5):
            _, reward, terminated, _, _ = env.step(0)
            rewards.append(reward)
            if terminated:
                break
        # Rewards should be finite numbers
        assert all(np.isfinite(r) for r in rewards)


# ═══════════════════════════════════════════════════════════════════════════
# Sharpe computation
# ═══════════════════════════════════════════════════════════════════════════


class TestSharpeComputation:
    def test_insufficient_data(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        assert tuner._compute_sharpe() == 0.0

    def test_one_entry(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        tuner._pnl_buffer.append(100.0)
        assert tuner._compute_sharpe() == 0.0

    def test_positive_sharpe(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        # Consistently positive returns → positive Sharpe
        for _ in range(20):
            tuner._pnl_buffer.append(100.0)
        tuner._pnl_buffer.append(101.0)  # tiny variance
        sharpe = tuner._compute_sharpe()
        assert sharpe > 0.0

    def test_zero_variance(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        for _ in range(10):
            tuner._pnl_buffer.append(50.0)
        # All identical → std ≈ 0 → sharpe = 0
        assert tuner._compute_sharpe() == 0.0


# ═══════════════════════════════════════════════════════════════════════════
# Save / Load
# ═══════════════════════════════════════════════════════════════════════════


class TestSaveLoad:
    def test_save_no_model_raises(self, tmp_path) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        with pytest.raises(ValueError, match="No model to save"):
            tuner.save(tmp_path / "model.zip")

    def test_load_missing_file_raises(self, tmp_path) -> None:
        pytest.importorskip("stable_baselines3")
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        with pytest.raises(FileNotFoundError):
            tuner.load(tmp_path / "nonexistent")


# ═══════════════════════════════════════════════════════════════════════════
# Integration
# ═══════════════════════════════════════════════════════════════════════════


class TestIntegration:
    def test_should_update_timing(self) -> None:
        cfg = PPOTunerConfig(enabled=True, update_every_n_cycles=10)
        tuner = PPOStrategyTuner(config=cfg)
        # No model → never update
        assert tuner.should_update(10) is False

        # With mock model → respects cycle interval
        tuner._model = MagicMock()
        assert tuner.should_update(0) is False  # 0 - 0 < 10
        assert tuner.should_update(9) is False  # 9 < 10
        assert tuner.should_update(10) is True   # 10 >= 10

    def test_disabled_returns_none(self) -> None:
        cfg = PPOTunerConfig(enabled=False)
        tuner = PPOStrategyTuner(config=cfg)
        result = tuner.update(
            cycle=100,
            pnl_tracker=_make_pnl_tracker(),
        )
        assert result is None

    def test_no_model_returns_none(self) -> None:
        cfg = PPOTunerConfig(enabled=True, update_every_n_cycles=1)
        tuner = PPOStrategyTuner(config=cfg)
        result = tuner.update(
            cycle=100,
            pnl_tracker=_make_pnl_tracker(),
        )
        assert result is None

    def test_has_model_property(self) -> None:
        tuner = PPOStrategyTuner(config=PPOTunerConfig())
        assert tuner.has_model is False
        tuner._model = MagicMock()
        assert tuner.has_model is True

    def test_update_with_mock_model(self) -> None:
        cfg = PPOTunerConfig(enabled=True, update_every_n_cycles=1)
        dc = _FakeDirectionalConfig(min_edge_cents=5, kelly_fraction_cap=0.15)
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)

        # Mock model that always returns action 1 (increase edge)
        mock_model = MagicMock()
        mock_model.predict.return_value = (np.array(1), None)
        tuner._model = mock_model

        result = tuner.update(
            cycle=1,
            pnl_tracker=_make_pnl_tracker(),
            drawdown_monitor=_make_drawdown_monitor(),
        )
        assert result is not None
        assert result["action"] == 1
        assert dc.min_edge_cents == 6  # increased by 1

    def test_update_tracks_last_cycle(self) -> None:
        cfg = PPOTunerConfig(enabled=True, update_every_n_cycles=10)
        dc = _FakeDirectionalConfig()
        tuner = PPOStrategyTuner(config=cfg, strategy_config=dc)

        mock_model = MagicMock()
        mock_model.predict.return_value = (np.array(0), None)
        tuner._model = mock_model

        # First update at cycle 10
        result = tuner.update(cycle=10, pnl_tracker=_make_pnl_tracker())
        assert result is not None

        # Cycle 15 — too soon
        result = tuner.update(cycle=15, pnl_tracker=_make_pnl_tracker())
        assert result is None

        # Cycle 20 — enough elapsed
        result = tuner.update(cycle=20, pnl_tracker=_make_pnl_tracker())
        assert result is not None


# ═══════════════════════════════════════════════════════════════════════════
# Replay data loading
# ═══════════════════════════════════════════════════════════════════════════


class TestReplayData:
    def test_load_empty_dir(self, tmp_path) -> None:
        data = PPOStrategyTuner._load_replay_data(str(tmp_path))
        assert data == []

    def test_load_nonexistent_dir(self) -> None:
        data = PPOStrategyTuner._load_replay_data("/tmp/nonexistent_ppo_dir")
        assert data == []

    def test_load_jsonl_file(self, tmp_path) -> None:
        log_file = tmp_path / "trades.jsonl"
        lines = [
            '{"event": "fill", "pnl_cents": 50, "edge_cents": 5}',
            '{"event": "settlement", "outcome_yes": true, "pnl_cents": 100}',
            '{"event": "settlement", "outcome_yes": false, "pnl_cents": -40}',
        ]
        log_file.write_text("\n".join(lines))

        data = PPOStrategyTuner._load_replay_data(str(tmp_path))
        assert len(data) == 3
        # First entry: no settlements yet → default 0.5 win rate
        assert abs(data[0]["win_rate_7d"] - 0.5) < 1e-5
        # Second entry: 1 win 0 losses → win_rate = 1.0
        assert abs(data[1]["win_rate_7d"] - 1.0) < 1e-5
        # Third entry: 1 win 1 loss → win_rate = 0.5
        assert abs(data[2]["win_rate_7d"] - 0.5) < 1e-5

    def test_load_skips_invalid_json(self, tmp_path) -> None:
        log_file = tmp_path / "trades.jsonl"
        log_file.write_text(
            '{"event": "fill", "pnl_cents": 50}\n'
            'not valid json\n'
            '{"event": "fill", "pnl_cents": 30}\n'
        )
        data = PPOStrategyTuner._load_replay_data(str(tmp_path))
        assert len(data) == 2

    def test_consecutive_losses_tracking(self, tmp_path) -> None:
        log_file = tmp_path / "trades.jsonl"
        lines = [
            '{"event": "settlement", "outcome_yes": false, "pnl_cents": -50}',
            '{"event": "settlement", "outcome_yes": false, "pnl_cents": -50}',
            '{"event": "settlement", "outcome_yes": true, "pnl_cents": 100}',
        ]
        log_file.write_text("\n".join(lines))

        data = PPOStrategyTuner._load_replay_data(str(tmp_path))
        assert data[0]["consecutive_losses"] == 1
        assert data[1]["consecutive_losses"] == 2
        assert data[2]["consecutive_losses"] == 0  # reset after win
