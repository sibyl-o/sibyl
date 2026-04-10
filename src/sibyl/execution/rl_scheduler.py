"""RL-based optimal execution scheduler using pure-numpy PPO.

Learns an adaptive execution schedule that minimises implementation shortfall
by choosing how aggressively to slice a parent order across time steps.  The
agent maps a 10-dimensional market state to one of *n_actions* discrete
intensity levels (e.g. 5 levels from 0-20% to 80-100% of remaining quantity)
and produces an :class:`ExecutionSchedule` of ``{time, quantity, urgency}``
slices.

Architecture::

    MarketState (10-dim)
        |
        +---> PolicyNet  -> softmax -> intensity probs (n_actions)
        |       tanh -- tanh -- softmax
        |
        +---> ValueNet   -> scalar  -> state value estimate
                tanh -- tanh -- linear

Training uses Proximal Policy Optimization (PPO-Clip) with Generalized
Advantage Estimation (GAE).  No gymnasium, stable-baselines3, or PyTorch
dependency is required -- all forward passes and gradient updates are
implemented in pure numpy.

Reward::

    reward = -|cost| - risk_aversion * cost^2

This penalises both execution cost and its variance, analogous to the
Almgren-Chriss mean-variance objective but learned from observed fills
rather than assumed impact models.

Usage::

    from sibyl.execution.rl_scheduler import (
        RLExecutionScheduler,
        RLSchedulerConfig,
        ExecutionSchedule,
    )

    scheduler = RLExecutionScheduler(RLSchedulerConfig())
    # Train on historical market episodes
    metrics = scheduler.train(episodes, n_steps=500)
    # Generate a schedule for live execution
    state = scheduler._state_features(market_data)
    schedule = scheduler.schedule(state, remaining_qty=100, remaining_time=1.0)

References:
    Schulman, J. et al. (2017). "Proximal Policy Optimization Algorithms."
    Almgren, R. & Chriss, N. (2001). "Optimal execution of portfolio
        transactions." J. Risk 3(2), 5-39.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class RLSchedulerConfig:
    """Configuration for the RL execution scheduler.

    Attributes:
        state_dim: Dimensionality of the market state vector.
        n_actions: Number of discrete execution intensity levels.
        hidden_dim: Hidden layer width for policy and value networks.
        gamma: Discount factor for future rewards.
        learning_rate: Step size for PPO gradient updates.
        clip_epsilon: PPO clipping range for the policy ratio.
        n_epochs_per_update: Number of PPO epochs per training update.
        risk_aversion: Quadratic cost penalty weight in the reward.
        gae_lambda: GAE lambda for advantage estimation.
        entropy_coeff: Entropy bonus coefficient for exploration.
        value_coeff: Value loss coefficient in the combined loss.
    """

    state_dim: int = 10
    n_actions: int = 5
    hidden_dim: int = 64
    gamma: float = 0.99
    learning_rate: float = 3e-4
    clip_epsilon: float = 0.2
    n_epochs_per_update: int = 4
    risk_aversion: float = 1e-4
    gae_lambda: float = 0.95
    entropy_coeff: float = 0.01
    value_coeff: float = 0.5

    def __post_init__(self) -> None:
        if self.state_dim < 1:
            raise ValueError(f"state_dim must be >= 1, got {self.state_dim}")
        if self.n_actions < 1:
            raise ValueError(f"n_actions must be >= 1, got {self.n_actions}")
        if self.hidden_dim < 1:
            raise ValueError(f"hidden_dim must be >= 1, got {self.hidden_dim}")
        if self.clip_epsilon <= 0:
            raise ValueError(f"clip_epsilon must be > 0, got {self.clip_epsilon}")


# ---------------------------------------------------------------------------
# Output dataclass
# ---------------------------------------------------------------------------


@dataclass
class ExecutionSchedule:
    """Output of the RL scheduler: a sequence of execution slices.

    Attributes:
        slices: List of dicts with keys ``time``, ``quantity``, ``urgency``.
        total_quantity: Sum of all slice quantities (should equal the input).
        expected_cost_bps: Estimated execution cost in basis points.
        vwap_target: Target VWAP price (0.0 if unknown).
    """

    slices: list[dict]
    total_quantity: int
    expected_cost_bps: float
    vwap_target: float


# ---------------------------------------------------------------------------
# Pure-numpy MLP helpers (mirrors rl_execution.py)
# ---------------------------------------------------------------------------


def _xavier_init(fan_in: int, fan_out: int, rng: np.random.Generator) -> np.ndarray:
    """Xavier / Glorot uniform initialization."""
    limit = np.sqrt(6.0 / (fan_in + fan_out))
    return rng.uniform(-limit, limit, size=(fan_in, fan_out)).astype(np.float32)


def _zeros(n: int) -> np.ndarray:
    return np.zeros(n, dtype=np.float32)


def _tanh(x: np.ndarray) -> np.ndarray:
    result: np.ndarray = np.tanh(x)
    return result


def _softmax(logits: np.ndarray) -> np.ndarray:
    """Numerically stable softmax."""
    shifted = logits - np.max(logits)
    exp_vals = np.exp(shifted)
    result: np.ndarray = exp_vals / exp_vals.sum()
    return result


# ---------------------------------------------------------------------------
# Policy + Value network (shared first hidden layer)
# ---------------------------------------------------------------------------


class _SchedulerNet:
    """Two-head MLP: policy (softmax) + value (scalar).

    Architecture::

        state (state_dim)
          |
          +---> W1 -> tanh -> W2_p -> tanh -> W3_p -> softmax -> probs (n_actions)
          |
          +---> W1 -> tanh -> W2_v -> tanh -> W3_v -> linear  -> value (1)

    The first layer (W1, b1) is shared between both heads.
    """

    def __init__(
        self,
        state_dim: int,
        hidden_dim: int,
        n_actions: int,
        rng: np.random.Generator,
    ) -> None:
        self.state_dim = state_dim
        self.hidden_dim = hidden_dim
        self.n_actions = n_actions

        # Shared layer
        self.W1 = _xavier_init(state_dim, hidden_dim, rng)
        self.b1 = _zeros(hidden_dim)

        # Policy head
        self.W2_p = _xavier_init(hidden_dim, hidden_dim, rng)
        self.b2_p = _zeros(hidden_dim)
        self.W3_p = _xavier_init(hidden_dim, n_actions, rng)
        self.b3_p = _zeros(n_actions)

        # Value head
        self.W2_v = _xavier_init(hidden_dim, hidden_dim, rng)
        self.b2_v = _zeros(hidden_dim)
        self.W3_v = _xavier_init(hidden_dim, 1, rng)
        self.b3_v = _zeros(1)

    def forward(self, state: np.ndarray) -> tuple[np.ndarray, float]:
        """Forward pass returning (action_probs, state_value)."""
        h1 = _tanh(state @ self.W1 + self.b1)

        # Policy head
        h2_p = _tanh(h1 @ self.W2_p + self.b2_p)
        logits = h2_p @ self.W3_p + self.b3_p
        probs = _softmax(logits)

        # Value head
        h2_v = _tanh(h1 @ self.W2_v + self.b2_v)
        value = float((h2_v @ self.W3_v + self.b3_v)[0])

        return probs, value

    def get_weights(self) -> dict[str, list]:
        """Serialize all weights to JSON-compatible dict."""
        return {
            "W1": self.W1.tolist(),
            "b1": self.b1.tolist(),
            "W2_p": self.W2_p.tolist(),
            "b2_p": self.b2_p.tolist(),
            "W3_p": self.W3_p.tolist(),
            "b3_p": self.b3_p.tolist(),
            "W2_v": self.W2_v.tolist(),
            "b2_v": self.b2_v.tolist(),
            "W3_v": self.W3_v.tolist(),
            "b3_v": self.b3_v.tolist(),
        }

    def set_weights(self, data: dict[str, list]) -> None:
        """Load weights from a JSON-deserialized dict."""
        self.W1 = np.array(data["W1"], dtype=np.float32)
        self.b1 = np.array(data["b1"], dtype=np.float32)
        self.W2_p = np.array(data["W2_p"], dtype=np.float32)
        self.b2_p = np.array(data["b2_p"], dtype=np.float32)
        self.W3_p = np.array(data["W3_p"], dtype=np.float32)
        self.b3_p = np.array(data["b3_p"], dtype=np.float32)
        self.W2_v = np.array(data["W2_v"], dtype=np.float32)
        self.b2_v = np.array(data["b2_v"], dtype=np.float32)
        self.W3_v = np.array(data["W3_v"], dtype=np.float32)
        self.b3_v = np.array(data["b3_v"], dtype=np.float32)


# ---------------------------------------------------------------------------
# Transition tuple stored in the experience buffer
# ---------------------------------------------------------------------------


@dataclass
class _Transition:
    """Single (s, a, r, log_prob, value) transition."""

    state: np.ndarray
    action: int
    reward: float
    log_prob: float
    value: float


# ---------------------------------------------------------------------------
# RL Execution Scheduler
# ---------------------------------------------------------------------------


class RLExecutionScheduler:
    """PPO-based optimal execution scheduler (pure numpy).

    Learns to partition a parent order into time-sliced child orders by
    choosing execution intensity levels from observed market states.  The
    policy network maps 10-dim state features to *n_actions* discrete
    intensity buckets, and the value network estimates future cost savings.

    The scheduler is stateless between calls to :meth:`schedule` -- it does
    not maintain an internal execution cursor.
    """

    def __init__(
        self,
        config: RLSchedulerConfig | None = None,
        seed: int = 42,
    ) -> None:
        self._config = config or RLSchedulerConfig()
        self._rng = np.random.default_rng(seed)
        self._net = _SchedulerNet(
            state_dim=self._config.state_dim,
            hidden_dim=self._config.hidden_dim,
            n_actions=self._config.n_actions,
            rng=self._rng,
        )
        self._update_count = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _forward(self, state: np.ndarray) -> tuple[np.ndarray, float]:
        """Forward pass: state -> (action_probs, value).

        Args:
            state: 1-D float32 array of shape ``(state_dim,)``.

        Returns:
            Tuple of ``(probs, value)`` where *probs* sums to 1.
        """
        return self._net.forward(state)

    def _state_features(self, market_data: dict) -> np.ndarray:
        """Extract a 10-dim state vector from market data.

        Expected keys (missing keys default to 0.0):
            remaining_qty_frac, remaining_time_frac, spread, volatility,
            volume_ratio, mid_price_change, order_imbalance, urgency,
            momentum, market_impact_est

        Returns:
            Float32 array of shape ``(state_dim,)``.
        """
        keys = [
            "remaining_qty_frac",
            "remaining_time_frac",
            "spread",
            "volatility",
            "volume_ratio",
            "mid_price_change",
            "order_imbalance",
            "urgency",
            "momentum",
            "market_impact_est",
        ]
        features = np.array(
            [float(market_data.get(k, 0.0)) for k in keys],
            dtype=np.float32,
        )
        # Pad or truncate to state_dim
        if len(features) < self._config.state_dim:
            padded = np.zeros(self._config.state_dim, dtype=np.float32)
            padded[: len(features)] = features
            return padded
        return features[: self._config.state_dim]

    def schedule(
        self,
        state: np.ndarray,
        remaining_qty: int,
        remaining_time: float,
    ) -> ExecutionSchedule:
        """Generate an execution schedule from the current market state.

        The policy selects an intensity level which determines what fraction
        of *remaining_qty* to execute in each of *n_actions* time slices.
        Higher intensity = more aggressive front-loading.

        Args:
            state: Market state vector of shape ``(state_dim,)``.
            remaining_qty: Total contracts still to execute.
            remaining_time: Fraction of execution horizon remaining, in [0, 1].

        Returns:
            An :class:`ExecutionSchedule` with ordered slices.
        """
        if remaining_qty <= 0:
            return ExecutionSchedule(
                slices=[],
                total_quantity=0,
                expected_cost_bps=0.0,
                vwap_target=0.0,
            )

        n_actions = self._config.n_actions
        probs, value = self._net.forward(state.astype(np.float32))

        # Select intensity level
        action_idx = int(self._rng.choice(n_actions, p=probs))

        # Map action to intensity: action 0 -> gentle (uniform),
        # action (n-1) -> aggressive (front-loaded)
        intensity = (action_idx + 1) / n_actions  # in (0, 1]

        # Generate slices: number of slices = n_actions (one per bucket)
        n_slices = max(1, n_actions)
        time_step = max(remaining_time / n_slices, 1e-8)

        # Distribute quantity: exponential weighting by intensity
        raw_weights = np.array(
            [intensity ** (i / max(n_slices - 1, 1)) for i in range(n_slices)],
            dtype=np.float64,
        )
        raw_weights /= raw_weights.sum()

        # Integer allocation with rounding residual on last slice
        raw_qtys = raw_weights * remaining_qty
        int_qtys = np.floor(raw_qtys).astype(int)
        residual = remaining_qty - int(int_qtys.sum())
        # Clamp residual to non-negative: rounding can overshoot when
        # remaining_qty is small relative to n_slices.
        int_qtys[-1] += max(0, residual)

        slices: list[dict] = []
        for i in range(n_slices):
            slices.append(
                {
                    "time": (i + 1) * time_step,
                    "quantity": int(int_qtys[i]),
                    "urgency": float(intensity * (1.0 - i / n_slices)),
                }
            )

        # Estimated cost (from value head, rough BPS mapping)
        expected_cost_bps = max(0.0, -value * 10.0)

        return ExecutionSchedule(
            slices=slices,
            total_quantity=remaining_qty,
            expected_cost_bps=expected_cost_bps,
            vwap_target=0.0,
        )

    def train(
        self,
        market_episodes: list[np.ndarray],
        n_steps: int = 500,
    ) -> dict[str, list[float]]:
        """Train the scheduler on simulated market episodes.

        Each episode is a 2-D array of shape ``(T, state_dim)`` representing
        a sequence of market states.  The agent steps through each episode,
        choosing intensity levels and receiving cost-based rewards.

        Args:
            market_episodes: List of episode arrays.
            n_steps: Total training iterations (cycles through episodes).

        Returns:
            Dict with ``policy_loss`` and ``value_loss`` history lists.
        """
        if not market_episodes:
            return {"policy_loss": [], "value_loss": []}

        policy_losses: list[float] = []
        value_losses: list[float] = []

        for step in range(n_steps):
            # Pick an episode (round-robin)
            episode = market_episodes[step % len(market_episodes)]
            if episode.ndim == 1:
                episode = episode.reshape(1, -1)

            # Collect trajectory
            states_list: list[np.ndarray] = []
            actions_list: list[int] = []
            rewards_list: list[float] = []
            log_probs_list: list[float] = []
            values_list: list[float] = []

            T = len(episode)
            remaining = 100  # Simulated parent order of 100 contracts

            for t in range(T):
                s = episode[t].astype(np.float32)
                # Inject remaining qty/time into first two features
                s_aug = s.copy()
                if len(s_aug) >= 2:
                    s_aug[0] = remaining / 100.0
                    s_aug[1] = (T - t) / T

                probs, value = self._net.forward(s_aug)
                action = int(self._rng.choice(self._config.n_actions, p=probs))
                log_prob = float(np.log(probs[action] + 1e-10))

                # Compute execution cost from intensity.
                # Ensure qty_executed is always >= 1 to guarantee progress
                # toward completing the parent order.
                intensity = (action + 1) / self._config.n_actions
                raw_qty = remaining * intensity / self._config.n_actions
                qty_executed = max(1, int(round(raw_qty)))
                qty_executed = min(qty_executed, remaining)

                # Simulated cost: higher intensity = higher impact
                cost = intensity * 0.01 * qty_executed
                reward = -abs(cost) - self._config.risk_aversion * cost * cost

                states_list.append(s_aug)
                actions_list.append(action)
                rewards_list.append(reward)
                log_probs_list.append(log_prob)
                values_list.append(value)

                remaining -= qty_executed
                if remaining <= 0:
                    break

            if len(states_list) < 2:
                continue

            # PPO update on this trajectory
            states_arr = np.array(states_list, dtype=np.float32)
            actions_arr = np.array(actions_list, dtype=np.int64)
            rewards_arr = np.array(rewards_list, dtype=np.float64)
            old_log_probs_arr = np.array(log_probs_list, dtype=np.float64)
            values_arr = np.array(values_list, dtype=np.float64)

            metrics = self._ppo_update(
                states_arr, actions_arr, rewards_arr, old_log_probs_arr, values_arr
            )
            policy_losses.append(metrics["policy_loss"])
            value_losses.append(metrics["value_loss"])

        return {"policy_loss": policy_losses, "value_loss": value_losses}

    # ------------------------------------------------------------------
    # PPO internals
    # ------------------------------------------------------------------

    def _compute_advantage(
        self,
        rewards: np.ndarray,
        values: np.ndarray,
    ) -> np.ndarray:
        """Generalized Advantage Estimation (GAE).

        delta_t = r_t + gamma * V(s_{t+1}) - V(s_t)
        A_t = sum_{l=0}^{T-t-1} (gamma * lambda)^l * delta_{t+l}

        Args:
            rewards: Shape ``(T,)`` rewards.
            values: Shape ``(T,)`` value estimates.

        Returns:
            Advantage array of shape ``(T,)``.
        """
        T = len(rewards)
        advantages = np.zeros(T, dtype=np.float64)
        gae = 0.0
        gamma = self._config.gamma
        lam = self._config.gae_lambda

        for t in reversed(range(T)):
            next_value = values[t + 1] if t + 1 < T else 0.0
            delta = rewards[t] + gamma * next_value - values[t]
            gae = delta + gamma * lam * gae
            advantages[t] = gae

        return advantages

    def _ppo_update(
        self,
        states: np.ndarray,
        actions: np.ndarray,
        rewards: np.ndarray,
        old_log_probs: np.ndarray,
        values: np.ndarray | None = None,
    ) -> dict[str, float]:
        """Perform a PPO-Clip gradient update.

        Args:
            states: Shape ``(T, state_dim)`` state batch.
            actions: Shape ``(T,)`` action indices.
            rewards: Shape ``(T,)`` observed rewards.
            old_log_probs: Shape ``(T,)`` log-probs under old policy.
            values: Shape ``(T,)`` old value estimates (recomputed if None).

        Returns:
            Dict with ``policy_loss`` and ``value_loss``.
        """
        T = len(states)
        if T < 2:
            return {"policy_loss": 0.0, "value_loss": 0.0}

        # Recompute values if not provided
        if values is None:
            values = np.array(
                [self._net.forward(states[i])[1] for i in range(T)],
                dtype=np.float64,
            )

        # GAE advantages
        advantages = self._compute_advantage(rewards, values)
        returns = advantages + values

        # Normalize advantages
        adv_std = advantages.std()
        if adv_std > 1e-8:
            advantages = (advantages - advantages.mean()) / adv_std

        eps = self._config.clip_epsilon
        lr = self._config.learning_rate

        policy_loss_total = 0.0
        value_loss_total = 0.0

        for epoch in range(self._config.n_epochs_per_update):
            for i in range(T):
                s = states[i]
                a = actions[i]
                adv = float(advantages[i])
                ret = float(returns[i])
                old_lp = float(old_log_probs[i])

                probs, value = self._net.forward(s)
                new_lp = float(np.log(probs[a] + 1e-10))

                # Policy ratio and clipped surrogate
                ratio = np.exp(new_lp - old_lp)
                surr1 = ratio * adv
                surr2 = np.clip(ratio, 1.0 - eps, 1.0 + eps) * adv
                policy_loss = -min(surr1, surr2)

                # Value loss (MSE)
                value_loss = 0.5 * (ret - value) ** 2

                # Analytical gradient step
                self._gradient_step(s, a, ret, adv, old_lp, lr)

                if epoch == 0:
                    policy_loss_total += policy_loss
                    value_loss_total += value_loss

        self._update_count += 1

        return {
            "policy_loss": policy_loss_total / T,
            "value_loss": value_loss_total / T,
        }

    def _gradient_step(
        self,
        state: np.ndarray,
        action: int,
        target_return: float,
        advantage: float,
        old_log_prob: float,
        lr: float,
    ) -> None:
        """REINFORCE-style analytical gradient step (mirrors rl_execution.py).

        Policy gradient: dL/d(logit_a) = -(advantage) * (1[a==j] - prob_j)
        Value gradient:  dL/d(value) = -(return - value)
        """
        # Forward pass, saving intermediates
        h1 = _tanh(state @ self._net.W1 + self._net.b1)

        # Policy head
        h2_p = _tanh(h1 @ self._net.W2_p + self._net.b2_p)
        logits = h2_p @ self._net.W3_p + self._net.b3_p
        probs = _softmax(logits)

        # Value head
        h2_v = _tanh(h1 @ self._net.W2_v + self._net.b2_v)
        value = float((h2_v @ self._net.W3_v + self._net.b3_v)[0])

        # --- Policy gradient (REINFORCE) ---
        dlogits = probs.copy()
        dlogits[action] -= 1.0
        dlogits *= -advantage

        # Backprop through policy head layer 3
        dW3_p = np.outer(h2_p, dlogits)
        db3_p = dlogits

        # Backprop through tanh at policy layer 2
        dh2_p = dlogits @ self._net.W3_p.T
        dh2_p_pre = dh2_p * (1.0 - h2_p**2)
        dW2_p = np.outer(h1, dh2_p_pre)
        db2_p = dh2_p_pre

        # --- Value gradient ---
        value_error = value - target_return
        dvalue_out = np.array([value_error], dtype=np.float32)

        dW3_v = np.outer(h2_v, dvalue_out)
        db3_v = dvalue_out

        dh2_v = dvalue_out @ self._net.W3_v.T
        dh2_v_pre = dh2_v * (1.0 - h2_v**2)
        dW2_v = np.outer(h1, dh2_v_pre)
        db2_v = dh2_v_pre

        # --- Shared layer gradient (sum of policy and value paths) ---
        dh1_p = dh2_p_pre @ self._net.W2_p.T
        dh1_v = dh2_v_pre @ self._net.W2_v.T
        dh1 = dh1_p + self._config.value_coeff * dh1_v
        dh1_pre = dh1 * (1.0 - h1**2)
        dW1 = np.outer(state, dh1_pre)
        db1 = dh1_pre

        # --- Apply gradients (SGD) ---
        vc = self._config.value_coeff

        self._net.W3_p -= lr * dW3_p
        self._net.b3_p -= lr * db3_p
        self._net.W2_p -= lr * dW2_p
        self._net.b2_p -= lr * db2_p

        self._net.W3_v -= lr * vc * dW3_v
        self._net.b3_v -= lr * vc * db3_v
        self._net.W2_v -= lr * vc * dW2_v
        self._net.b2_v -= lr * vc * db2_v

        self._net.W1 -= lr * dW1
        self._net.b1 -= lr * db1

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save network weights and config to a JSON file."""
        path = Path(path)
        data = {
            "config": {
                "state_dim": self._config.state_dim,
                "hidden_dim": self._config.hidden_dim,
                "n_actions": self._config.n_actions,
            },
            "weights": self._net.get_weights(),
            "update_count": self._update_count,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))
        logger.info("RL scheduler saved to %s", path)

    @classmethod
    def load(cls, path: str | Path, seed: int = 42) -> RLExecutionScheduler:
        """Load network weights from a JSON file.

        Args:
            path: File path to a previously saved scheduler.
            seed: RNG seed for the restored scheduler.

        Returns:
            A new :class:`RLExecutionScheduler` with loaded weights.

        Raises:
            FileNotFoundError: If *path* does not exist.
        """
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"RL scheduler not found at {p}")
        data = json.loads(p.read_text())
        cfg_data = data.get("config", {})
        config = RLSchedulerConfig(
            state_dim=cfg_data.get("state_dim", 10),
            hidden_dim=cfg_data.get("hidden_dim", 64),
            n_actions=cfg_data.get("n_actions", 5),
        )
        scheduler = cls(config=config, seed=seed)
        scheduler._net.set_weights(data["weights"])
        scheduler._update_count = data.get("update_count", 0)
        logger.info("RL scheduler loaded from %s", p)
        return scheduler
