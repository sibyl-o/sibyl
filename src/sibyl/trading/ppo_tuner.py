"""PPO reinforcement learning agent for dynamic strategy parameter tuning.

Trains offline from JSONL trade logs and applies online (inference-only)
every N poll cycles to adjust DirectionalStrategy's ``min_edge_cents``
and ``kelly_fraction_cap``.  All parameter mutations are safety-clamped
to configurable bounds.

Architecture:
    TradingEnv (Gymnasium) — 7-dim observation, Discrete(5) action
    PPOStrategyTuner       — wraps SB3 PPO, build_observation, apply_action

Usage (offline training):
    tuner = PPOStrategyTuner(config=PPOTunerConfig(enabled=True))
    metrics = tuner.train_offline(log_dir="logs/trading", timesteps=10_000)
    tuner.save("models/ppo_tuner.zip")

Usage (online in LiveTrader):
    tuner.load("models/ppo_tuner.zip")
    result = tuner.update(cycle=42, pnl_tracker=pnl, ...)
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

try:
    import gymnasium
    from gymnasium import spaces
    from stable_baselines3 import PPO as SB3_PPO

    _HAS_SB3 = True
except ImportError:
    gymnasium = None  # type: ignore[assignment]
    spaces = None  # type: ignore[assignment]
    SB3_PPO = None  # type: ignore[assignment,misc]
    _HAS_SB3 = False

logger = logging.getLogger(__name__)


@dataclass
class PPOTunerConfig:
    """Configuration for the PPO strategy tuner.

    Bounds are safety rails — the RL agent can never push parameters
    outside ``[floor, ceiling]`` regardless of policy output.
    """

    enabled: bool = False
    update_every_n_cycles: int = 50
    # Edge bounds (cents)
    min_edge_floor: int = 3
    min_edge_ceiling: int = 15
    # Kelly cap bounds
    kelly_cap_floor: float = 0.05
    kelly_cap_ceiling: float = 0.25
    # Step sizes per action
    edge_step_cents: int = 1
    kelly_step: float = 0.02
    # Model persistence
    model_path: str = ""
    # Offline training
    offline_log_dir: str = ""
    offline_training_steps: int = 10_000
    # Reward: rolling Sharpe window
    sharpe_window_hours: float = 24.0


# ---------------------------------------------------------------------------
# Gymnasium environment
# ---------------------------------------------------------------------------


class TradingEnv(gymnasium.Env if _HAS_SB3 else object):  # type: ignore[misc]
    """Gymnasium-compatible environment for offline PPO training.

    Observation (7-dim Box, all in [-1, 1] or [0, 1]):
        0: win_rate_7d          — 7-day rolling win rate [0, 1]
        1: daily_pnl_pct        — daily P&L as fraction of bankroll [-1, 1]
        2: drawdown_pct         — current drawdown [0, 1]
        3: position_count_norm  — open positions / 20 (capped) [0, 1]
        4: regime_state          — HMM regime (0=bull, 1=neutral, 2=bear) / 2 [0, 1]
        5: avg_edge_cents_norm  — average edge / 20 (capped) [0, 1]
        6: consecutive_losses   — consecutive losses / 10 (capped) [0, 1]

    Action (Discrete(5)):
        0: hold (no change)
        1: increase min_edge_cents by edge_step
        2: decrease min_edge_cents by edge_step
        3: increase kelly_fraction_cap by kelly_step
        4: decrease kelly_fraction_cap by kelly_step

    Reward: delta of rolling Sharpe ratio (encourages improving risk-adjusted returns).
    """

    # Gymnasium API fields
    metadata: dict[str, Any] = {"render_modes": []}

    def __init__(self, replay_data: list[dict], config: PPOTunerConfig | None = None):
        if not _HAS_SB3:
            raise ImportError(
                "stable-baselines3 and gymnasium required. Install with: pip install 'sibyl[rl]'"
            )

        self.observation_space = spaces.Box(
            low=-1.0,
            high=1.0,
            shape=(7,),
            dtype=np.float32,
        )
        self.action_space: spaces.Discrete = spaces.Discrete(5)
        self.render_mode = None

        self._replay = replay_data
        self._config = config or PPOTunerConfig()
        self._step_idx = 0
        self._prev_sharpe = 0.0
        self._pnl_buffer: deque[float] = deque(maxlen=200)

        # Virtual strategy params (mutated during training)
        self._virtual_edge = 5
        self._virtual_kelly = 0.15

    @property
    def np_random(self) -> np.random.Generator:
        """Gymnasium-compatible RNG (seeded via reset)."""
        if not hasattr(self, "_np_random"):
            self._np_random = np.random.default_rng()
        return self._np_random

    def reset(
        self,
        *,
        seed: int | None = None,
        options: dict | None = None,
    ) -> tuple[np.ndarray, dict]:
        """Reset environment to the beginning of the replay."""
        if seed is not None:
            self._np_random = np.random.default_rng(seed)
        self._step_idx = 0
        self._prev_sharpe = 0.0
        self._pnl_buffer.clear()
        self._virtual_edge = 5
        self._virtual_kelly = 0.15
        obs = self._get_observation()
        return obs, {}

    def step(self, action: int) -> tuple[np.ndarray, float, bool, bool, dict]:
        """Apply action, advance one step, return (obs, reward, terminated, truncated, info)."""
        # Apply action to virtual params
        self._apply_virtual_action(action)

        # Advance replay
        self._step_idx += 1
        terminated = self._step_idx >= len(self._replay)
        truncated = False

        if terminated:
            return self._get_observation(), 0.0, True, False, {}

        # Record P&L from current step
        step_data = self._replay[self._step_idx]
        pnl = step_data.get("pnl_cents", 0.0)
        self._pnl_buffer.append(float(pnl))

        # Reward = delta Sharpe
        sharpe = self._compute_sharpe()
        reward = float(sharpe - self._prev_sharpe)
        self._prev_sharpe = sharpe

        obs = self._get_observation()
        return obs, reward, terminated, truncated, {"sharpe": sharpe}

    def _get_observation(self) -> np.ndarray:
        """Build observation from current replay step."""
        if self._step_idx >= len(self._replay):
            return np.zeros(7, dtype=np.float32)

        d = self._replay[self._step_idx]
        obs = np.array(
            [
                np.clip(d.get("win_rate_7d", 0.5), 0.0, 1.0),
                np.clip(d.get("daily_pnl_pct", 0.0), -1.0, 1.0),
                np.clip(d.get("drawdown_pct", 0.0), 0.0, 1.0),
                np.clip(d.get("position_count", 0) / 20.0, 0.0, 1.0),
                np.clip(d.get("regime_state", 1) / 2.0, 0.0, 1.0),
                np.clip(d.get("avg_edge_cents", 5) / 20.0, 0.0, 1.0),
                np.clip(d.get("consecutive_losses", 0) / 10.0, 0.0, 1.0),
            ],
            dtype=np.float32,
        )
        return obs

    def _apply_virtual_action(self, action: int) -> None:
        """Apply action to virtual strategy parameters with clamping."""
        cfg = self._config
        if action == 1:
            self._virtual_edge = min(self._virtual_edge + cfg.edge_step_cents, cfg.min_edge_ceiling)
        elif action == 2:
            self._virtual_edge = max(self._virtual_edge - cfg.edge_step_cents, cfg.min_edge_floor)
        elif action == 3:
            self._virtual_kelly = min(self._virtual_kelly + cfg.kelly_step, cfg.kelly_cap_ceiling)
        elif action == 4:
            self._virtual_kelly = max(self._virtual_kelly - cfg.kelly_step, cfg.kelly_cap_floor)

    def _compute_sharpe(self) -> float:
        """Rolling Sharpe ratio from P&L buffer."""
        if len(self._pnl_buffer) < 2:
            return 0.0
        arr = np.array(self._pnl_buffer, dtype=np.float64)
        std = arr.std()
        if std < 1e-10:
            return 0.0
        return float(arr.mean() / std)


# ---------------------------------------------------------------------------
# PPO Strategy Tuner
# ---------------------------------------------------------------------------


class PPOStrategyTuner:
    """PPO-based online tuner for DirectionalStrategy parameters.

    Trained offline from trade logs, applied online every N cycles via
    ``model.predict()`` (inference only — no gradient updates in production).
    """

    def __init__(
        self,
        config: PPOTunerConfig,
        strategy_config: Any | None = None,
    ):
        self._config = config
        self._strategy_config = strategy_config  # DirectionalConfig reference (mutated in-place)
        self._model: Any = None  # SB3 PPO model
        self._pnl_buffer: deque[float] = deque(maxlen=500)
        self._last_update_cycle = 0
        self._prev_sharpe = 0.0

    @property
    def has_model(self) -> bool:
        """Whether a trained PPO model is loaded."""
        return self._model is not None

    def should_update(self, cycle: int) -> bool:
        """Check if enough cycles have elapsed for the next update."""
        if not self._config.enabled:
            return False
        if self._model is None:
            return False
        return (cycle - self._last_update_cycle) >= self._config.update_every_n_cycles

    def build_observation(
        self,
        pnl_tracker: Any,
        drawdown_monitor: Any | None,
        regime_state: int = 1,
        avg_edge_cents: float = 5.0,
    ) -> np.ndarray:
        """Build a 7-dim observation vector from live trading state.

        Args:
            pnl_tracker: PnLTracker instance.
            drawdown_monitor: DrawdownMonitor instance (or None).
            regime_state: Current HMM regime (0=bull, 1=neutral, 2=bear).
            avg_edge_cents: Average signal edge in cents this cycle.

        Returns:
            7-dim float32 array normalized to [-1, 1] / [0, 1].
        """
        summary = pnl_tracker.summary()

        # Win rate from settlements
        total = summary.get("settlements_won", 0) + summary.get("settlements_lost", 0)
        win_rate = summary.get("settlements_won", 0) / total if total > 0 else 0.5

        # Daily P&L as fraction of equity
        equity = summary.get("total_equity_cents", 1)
        daily_pnl_pct = summary.get("realized_pnl_cents", 0) / max(equity, 1)

        # Drawdown
        dd_pct = 0.0
        if drawdown_monitor is not None:
            dd_pct = drawdown_monitor.max_drawdown_pct

        # Position count
        pos_count = summary.get("open_positions", 0)

        # Consecutive losses (approximate from tracker)
        consec = getattr(pnl_tracker, "_consecutive_losses", 0)

        obs = np.array(
            [
                np.clip(win_rate, 0.0, 1.0),
                np.clip(daily_pnl_pct, -1.0, 1.0),
                np.clip(dd_pct, 0.0, 1.0),
                np.clip(pos_count / 20.0, 0.0, 1.0),
                np.clip(regime_state / 2.0, 0.0, 1.0),
                np.clip(avg_edge_cents / 20.0, 0.0, 1.0),
                np.clip(consec / 10.0, 0.0, 1.0),
            ],
            dtype=np.float32,
        )
        return obs

    def update(
        self,
        cycle: int,
        pnl_tracker: Any,
        drawdown_monitor: Any | None = None,
        regime_state: int = 1,
        avg_edge_cents: float = 5.0,
    ) -> dict | None:
        """Run one PPO inference step and apply the chosen action.

        Returns action metadata dict if an update was applied, None otherwise.
        """
        if not self.should_update(cycle):
            return None

        self._last_update_cycle = cycle

        obs = self.build_observation(
            pnl_tracker,
            drawdown_monitor,
            regime_state,
            avg_edge_cents,
        )

        # Inference (deterministic=True for exploitation)
        action, _states = self._model.predict(obs, deterministic=True)
        action_int = int(action)

        result = self._apply_action(action_int)

        # Track P&L for Sharpe computation
        summary = pnl_tracker.summary()
        self._pnl_buffer.append(summary.get("realized_pnl_cents", 0))

        return result

    def _apply_action(self, action: int) -> dict:
        """Apply the RL action to the live DirectionalConfig with safety clamping.

        Returns metadata about the action taken.
        """
        cfg = self._strategy_config
        if cfg is None:
            return {"action": action, "skipped": True}

        # Trading C5: Log all mutations for audit trail (config is still mutated
        # in-place — bounded by floor/ceiling rails, but logged for rollback)
        old_edge = cfg.min_edge_cents
        old_kelly = cfg.kelly_fraction_cap
        logger.info("PPO tuner action=%d: edge=%d→?, kelly=%.3f→?", action, old_edge, old_kelly)

        if action == 1:
            cfg.min_edge_cents = min(
                cfg.min_edge_cents + self._config.edge_step_cents,
                self._config.min_edge_ceiling,
            )
        elif action == 2:
            cfg.min_edge_cents = max(
                cfg.min_edge_cents - self._config.edge_step_cents,
                self._config.min_edge_floor,
            )
        elif action == 3:
            cfg.kelly_fraction_cap = min(
                cfg.kelly_fraction_cap + self._config.kelly_step,
                self._config.kelly_cap_ceiling,
            )
        elif action == 4:
            cfg.kelly_fraction_cap = max(
                cfg.kelly_fraction_cap - self._config.kelly_step,
                self._config.kelly_cap_floor,
            )

        return {
            "action": action,
            "min_edge_cents": cfg.min_edge_cents,
            "kelly_fraction_cap": cfg.kelly_fraction_cap,
            "min_edge_delta": cfg.min_edge_cents - old_edge,
            "kelly_delta": cfg.kelly_fraction_cap - old_kelly,
        }

    def _compute_sharpe(self) -> float:
        """Rolling Sharpe from internal P&L buffer."""
        if len(self._pnl_buffer) < 2:
            return 0.0
        arr = np.array(self._pnl_buffer, dtype=np.float64)
        std = arr.std()
        if std < 1e-10:
            return 0.0
        return float(arr.mean() / std)

    # ------------------------------------------------------------------
    # Offline training
    # ------------------------------------------------------------------

    def train_offline(
        self,
        log_dir: str | None = None,
        timesteps: int | None = None,
    ) -> dict:
        """Train PPO offline from JSONL trade logs.

        Args:
            log_dir: Directory containing ``*.jsonl`` trade log files.
                     Falls back to ``config.offline_log_dir``.
            timesteps: Number of training timesteps.
                       Falls back to ``config.offline_training_steps``.

        Returns:
            Training metrics dict.
        """
        if not _HAS_SB3:
            raise ImportError(
                "stable-baselines3 and gymnasium required. Install with: pip install 'sibyl[rl]'"
            )

        log_dir = log_dir or self._config.offline_log_dir
        timesteps = timesteps or self._config.offline_training_steps

        replay_data = self._load_replay_data(log_dir)
        if not replay_data:
            raise ValueError(f"No replay data found in {log_dir}")

        env = TradingEnv(replay_data, config=self._config)
        self._model = SB3_PPO(
            "MlpPolicy",
            env,
            verbose=0,
            n_steps=min(128, len(replay_data)),
            batch_size=min(64, len(replay_data)),
        )

        t0 = time.monotonic()
        self._model.learn(total_timesteps=timesteps)
        elapsed = time.monotonic() - t0

        return {
            "timesteps": timesteps,
            "replay_steps": len(replay_data),
            "elapsed_seconds": round(elapsed, 1),
            "log_dir": log_dir,
        }

    @staticmethod
    def _load_replay_data(log_dir: str) -> list[dict]:
        """Load and parse JSONL trade logs into replay snapshots."""
        log_path = Path(log_dir)
        if not log_path.exists():
            return []

        entries: list[dict] = []
        for f in sorted(log_path.glob("*.jsonl")):
            for line in f.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    entries.append(entry)
                except json.JSONDecodeError:
                    continue

        # Convert raw log entries to observation-compatible snapshots
        snapshots: list[dict] = []
        wins, losses = 0, 0
        consec_losses = 0
        cumulative_pnl = 0.0

        for entry in entries:
            event_type = entry.get("event", entry.get("type", ""))
            pnl = entry.get("pnl_cents", entry.get("realized_pnl_cents", 0))
            cumulative_pnl += pnl

            if event_type == "settlement":
                # Determine win/loss from realized PnL, not just outcome_yes.
                # A NO-side bet wins when outcome_yes is False (pnl > 0).
                if pnl > 0:
                    wins += 1
                    consec_losses = 0
                elif pnl < 0:
                    losses += 1
                    consec_losses += 1
                else:
                    # Zero PnL (e.g. cancelled) — no-op for win/loss tracking
                    pass

            total = wins + losses
            win_rate = wins / total if total > 0 else 0.5

            snapshots.append(
                {
                    "win_rate_7d": win_rate,
                    "daily_pnl_pct": np.clip(cumulative_pnl / 10000.0, -1.0, 1.0),
                    "drawdown_pct": max(0.0, -cumulative_pnl / 10000.0),
                    "position_count": entry.get("position_count", 0),
                    "regime_state": entry.get("regime", 1),
                    "avg_edge_cents": entry.get("edge_cents", 5),
                    "consecutive_losses": consec_losses,
                    "pnl_cents": pnl,
                }
            )

        return snapshots

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save the trained PPO model to disk."""
        if self._model is None:
            raise ValueError("No model to save — train or load first")
        self._model.save(str(path))
        logger.info("PPO tuner model saved to %s", path)

    def load(self, path: str | Path) -> None:
        """Load a trained PPO model from disk.

        Raises:
            FileNotFoundError: If the model file doesn't exist.
            ImportError: If stable-baselines3 is not installed.
        """
        if not _HAS_SB3:
            raise ImportError("stable-baselines3 required. Install with: pip install 'sibyl[rl]'")
        path = Path(path)
        # SB3 adds .zip automatically if not present
        if not path.exists() and not path.with_suffix(".zip").exists():
            raise FileNotFoundError(f"PPO model not found at {path}")
        self._model = SB3_PPO.load(str(path))
        logger.info("PPO tuner model loaded from %s", path)
