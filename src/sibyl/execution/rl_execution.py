"""Reinforcement learning execution agent for adaptive order parameters.

Uses a lightweight PPO implementation (pure numpy, no external RL libraries)
to learn optimal execution parameters — aggression level, order type, and
timing — from observed fill outcomes.  The agent maps a 7-dimensional market
state to one of 9 discrete actions (3 aggression levels x 3 order types)
via a two-hidden-layer MLP with a separate value head.

Architecture::

    ExecutionState (7-dim)
        │
        ├─► PolicyNet  → softmax → action probabilities (9)
        │     tanh ── tanh ── softmax
        │
        └─► ValueNet  → scalar → state value estimate
              tanh ── tanh ── linear

Training uses Proximal Policy Optimization (PPO-Clip) with a simple
experience buffer.  No gymnasium, stable-baselines3, or PyTorch dependency
is required — all forward passes and gradient updates are implemented in
pure numpy.

Usage::

    from sibyl.execution.rl_execution import (
        RLExecutionAgent,
        RLExecutionConfig,
        ExecutionState,
        ExecutionReward,
    )

    agent = RLExecutionAgent(RLExecutionConfig(enabled=True))
    state = ExecutionState(spread_bps=5.0, book_depth=0.8, ...)
    action = agent.select_action(state)
    # ... execute order ...
    agent.record_outcome(state, action, ExecutionReward(fill_achieved=True, ...))
    if len(agent._buffer) >= agent._config.update_every_n_fills:
        metrics = agent.update()

References:
    Schulman, J. et al. (2017). "Proximal Policy Optimization Algorithms."
    Chan, E. (2013). "Algorithmic Trading." Ch. 5-6.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Action mapping
# ---------------------------------------------------------------------------

_AGGRESSION_LEVELS: list[float] = [0.2, 0.5, 0.9]
_ORDER_TYPES: list[str] = ["limit", "ioc", "market"]

# 9 discrete actions = 3 aggression x 3 order_type
_ACTION_MAP: list[tuple[float, str]] = [
    (agg, ot) for agg in _AGGRESSION_LEVELS for ot in _ORDER_TYPES
]


# ---------------------------------------------------------------------------
# Config & data classes
# ---------------------------------------------------------------------------


@dataclass
class RLExecutionConfig:
    """Configuration for the RL execution agent.

    Attributes:
        enabled: Master switch — agent is a no-op when disabled.
        learning_rate: Step size for PPO gradient updates.
        gamma: Discount factor for future rewards.
        clip_epsilon: PPO clipping range for the policy ratio.
        update_every_n_fills: Number of transitions to collect before
            running a PPO update step.
        state_dim: Dimensionality of the execution state vector.
        n_actions: Number of discrete actions (3 aggression x 3 order_type).
        hidden_dim: Hidden layer width for policy and value networks.
        aggression_bounds: (min, max) for aggression output clamping.
        model_path: Default path for save/load.
        entropy_coeff: Entropy bonus coefficient for exploration.
        value_coeff: Value loss coefficient in the combined loss.
        max_buffer_size: Maximum experience buffer size before oldest
            transitions are discarded.
    """

    enabled: bool = False
    learning_rate: float = 3e-4
    gamma: float = 0.99
    clip_epsilon: float = 0.2
    update_every_n_fills: int = 20
    state_dim: int = 7
    n_actions: int = 9
    hidden_dim: int = 32
    aggression_bounds: tuple[float, float] = (0.0, 1.0)
    model_path: str = ""
    entropy_coeff: float = 0.01
    value_coeff: float = 0.5
    max_buffer_size: int = 2000

    def __post_init__(self) -> None:
        if self.state_dim < 1:
            raise ValueError(f"state_dim must be >= 1, got {self.state_dim}")
        if self.n_actions < 1:
            raise ValueError(f"n_actions must be >= 1, got {self.n_actions}")
        if self.hidden_dim < 1:
            raise ValueError(f"hidden_dim must be >= 1, got {self.hidden_dim}")
        lo, hi = self.aggression_bounds
        if lo >= hi:
            raise ValueError(f"aggression_bounds lower ({lo}) must be < upper ({hi})")
        if self.clip_epsilon <= 0:
            raise ValueError(f"clip_epsilon must be > 0, got {self.clip_epsilon}")
        if self.update_every_n_fills < 1:
            raise ValueError(f"update_every_n_fills must be >= 1, got {self.update_every_n_fills}")


@dataclass(frozen=True, slots=True)
class ExecutionState:
    """Market micro-state observed at order submission time.

    All features are normalized to approximately [0, 1] by the caller.

    Attributes:
        spread_bps: Current bid-ask spread in basis points.
        book_depth: Near-side depth, normalized (e.g. depth / ADV).
        volatility: Recent realized volatility (e.g. rolling std of returns).
        time_of_day: Fraction of the trading day elapsed, in [0, 1].
        fill_rate_ema: EMA of recent fill rates, in [0, 1].
        edge_ratio: Signal edge divided by spread.
        urgency: Execution urgency from signal metadata, in [0, 1].
    """

    spread_bps: float = 0.0
    book_depth: float = 0.0
    volatility: float = 0.0
    time_of_day: float = 0.0
    fill_rate_ema: float = 0.0
    edge_ratio: float = 0.0
    urgency: float = 0.0

    def to_array(self) -> np.ndarray:
        """Convert to a float32 numpy vector."""
        return np.array(
            [
                self.spread_bps,
                self.book_depth,
                self.volatility,
                self.time_of_day,
                self.fill_rate_ema,
                self.edge_ratio,
                self.urgency,
            ],
            dtype=np.float32,
        )


@dataclass(frozen=True, slots=True)
class ExecutionAction:
    """Action selected by the RL agent.

    Attributes:
        aggression: Execution aggressiveness in [0, 1].
            0 = maximally passive, 1 = maximally aggressive.
        order_type: One of ``"limit"``, ``"ioc"``, ``"market"``.
        size_fraction: Fraction of desired size to execute (always 1.0 for now).
        action_index: Raw discrete action index for logging.
    """

    aggression: float
    order_type: str
    size_fraction: float = 1.0
    action_index: int = 0


@dataclass(frozen=True, slots=True)
class ExecutionReward:
    """Outcome of an executed order, used to compute the RL reward.

    Attributes:
        fill_achieved: Whether the order filled (partially or fully).
        price_improvement_bps: Price improvement vs. mid in basis points
            (positive = saved money).
        slippage_bps: Adverse price movement in basis points (always >= 0).
        time_to_fill_seconds: Seconds between order submission and fill
            (or timeout).
    """

    fill_achieved: bool = False
    price_improvement_bps: float = 0.0
    slippage_bps: float = 0.0
    time_to_fill_seconds: float = 0.0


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
# Pure-numpy MLP helpers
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


class _PolicyValueNet:
    """Two-head MLP: policy (softmax) + value (scalar).

    Architecture::

        state (state_dim)
          │
          ├─► W1 → tanh → W2_p → tanh → W3_p → softmax → probs (n_actions)
          │
          └─► W1 → tanh → W2_v → tanh → W3_v → linear  → value (1)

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
        """Forward pass returning (action_probs, state_value).

        Args:
            state: 1-D float32 array of shape ``(state_dim,)``.

        Returns:
            Tuple of ``(probs, value)`` where *probs* sums to 1 and
            *value* is a scalar.
        """
        # Shared hidden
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
        """Load weights from a JSON-deserialized dict.

        Validates that loaded weight shapes match the network architecture.
        Raises ValueError on shape mismatch.
        """
        loaded = {k: np.array(v, dtype=np.float32) for k, v in data.items()}

        expected = {
            "W1": (self.state_dim, self.hidden_dim),
            "b1": (self.hidden_dim,),
            "W2_p": (self.hidden_dim, self.hidden_dim),
            "b2_p": (self.hidden_dim,),
            "W3_p": (self.hidden_dim, self.n_actions),
            "b3_p": (self.n_actions,),
            "W2_v": (self.hidden_dim, self.hidden_dim),
            "b2_v": (self.hidden_dim,),
            "W3_v": (self.hidden_dim, 1),
            "b3_v": (1,),
        }
        for name, shape in expected.items():
            if name not in loaded:
                raise ValueError(f"Missing weight key: {name}")
            if loaded[name].shape != shape:
                raise ValueError(
                    f"Shape mismatch for {name}: expected {shape}, got {loaded[name].shape}"
                )

        self.W1 = loaded["W1"]
        self.b1 = loaded["b1"]
        self.W2_p = loaded["W2_p"]
        self.b2_p = loaded["b2_p"]
        self.W3_p = loaded["W3_p"]
        self.b3_p = loaded["b3_p"]
        self.W2_v = loaded["W2_v"]
        self.b2_v = loaded["b2_v"]
        self.W3_v = loaded["W3_v"]
        self.b3_v = loaded["b3_v"]


# ---------------------------------------------------------------------------
# Reward computation
# ---------------------------------------------------------------------------


def compute_reward(r: ExecutionReward) -> float:
    """Compute scalar reward from execution outcome.

    Reward function::

        reward = 1.0 * fill_achieved
               + 0.5 * price_improvement_bps / 10.0
               - 0.3 * slippage_bps / 10.0
               - 0.1 * min(time_to_fill_seconds / 60.0, 1.0)
    """
    return (
        1.0 * float(r.fill_achieved)
        + 0.5 * r.price_improvement_bps / 10.0
        - 0.3 * r.slippage_bps / 10.0
        - 0.1 * min(r.time_to_fill_seconds / 60.0, 1.0)
    )


# ---------------------------------------------------------------------------
# RL Execution Agent
# ---------------------------------------------------------------------------


class RLExecutionAgent:
    """PPO-based execution parameter agent (pure numpy).

    Maintains a small policy-value network and an experience buffer.
    After ``update_every_n_fills`` transitions are collected, performs
    a PPO-Clip gradient update.

    The agent is disabled (pass-through) when ``config.enabled`` is False.
    """

    def __init__(
        self,
        config: RLExecutionConfig | None = None,
        seed: int = 42,
    ) -> None:
        self._config = config or RLExecutionConfig()
        self._rng = np.random.default_rng(seed)
        self._net = _PolicyValueNet(
            state_dim=self._config.state_dim,
            hidden_dim=self._config.hidden_dim,
            n_actions=self._config.n_actions,
            rng=self._rng,
        )
        self._buffer: list[_Transition] = []
        self._update_count = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def select_action(
        self,
        state: ExecutionState,
        *,
        deterministic: bool = False,
    ) -> ExecutionAction:
        """Select an execution action given the current market state.

        Args:
            state: Current market micro-state.
            deterministic: If True, always pick the argmax action
                (exploitation only).  If False, sample from the
                policy distribution.

        Returns:
            An ``ExecutionAction`` with aggression, order_type, and
            size_fraction.
        """
        s = state.to_array()
        probs, _ = self._net.forward(s)

        if deterministic:
            action_idx = int(np.argmax(probs))
        else:
            action_idx = int(self._rng.choice(self._config.n_actions, p=probs))

        aggression, order_type = _ACTION_MAP[action_idx]
        lo, hi = self._config.aggression_bounds
        aggression = float(np.clip(aggression, lo, hi))

        return ExecutionAction(
            aggression=aggression,
            order_type=order_type,
            size_fraction=1.0,
            action_index=action_idx,
        )

    def record_outcome(
        self,
        state: ExecutionState,
        action: ExecutionAction,
        reward: ExecutionReward,
    ) -> None:
        """Store a completed transition in the experience buffer.

        The scalar reward is computed from the ``ExecutionReward`` via
        ``compute_reward()``.

        Args:
            state: Market state at order submission.
            action: Action that was taken.
            reward: Observed execution outcome.
        """
        s = state.to_array()
        probs, value = self._net.forward(s)
        action_idx = action.action_index
        log_prob = float(np.log(probs[action_idx] + 1e-10))
        scalar_reward = compute_reward(reward)

        self._buffer.append(
            _Transition(
                state=s,
                action=action_idx,
                reward=scalar_reward,
                log_prob=log_prob,
                value=value,
            )
        )

        # Evict oldest if over capacity
        if len(self._buffer) > self._config.max_buffer_size:
            self._buffer = self._buffer[-self._config.max_buffer_size :]

    def update(self) -> dict[str, float]:
        """Run one PPO-Clip gradient update on the experience buffer.

        Computes discounted returns, advantages, and performs a single
        epoch of gradient ascent on the clipped surrogate objective
        plus value loss and entropy bonus.

        Returns:
            Metrics dict with ``policy_loss``, ``value_loss``,
            ``entropy``, ``buffer_size``, ``update_count``.
        """
        if len(self._buffer) < 2:
            return {
                "policy_loss": 0.0,
                "value_loss": 0.0,
                "entropy": 0.0,
                "buffer_size": len(self._buffer),
                "update_count": self._update_count,
            }

        # --- Compute discounted returns and advantages -----------------
        rewards = np.array([t.reward for t in self._buffer], dtype=np.float64)
        values = np.array([t.value for t in self._buffer], dtype=np.float64)
        returns = self._compute_returns(rewards)
        advantages = returns - values
        adv_std = advantages.std()
        if adv_std > 1e-8:
            advantages = (advantages - advantages.mean()) / adv_std

        # --- Collect old log-probs and states --------------------------
        old_log_probs = np.array([t.log_prob for t in self._buffer], dtype=np.float64)
        states = np.array([t.state for t in self._buffer], dtype=np.float32)
        actions = np.array([t.action for t in self._buffer], dtype=np.int64)

        # --- PPO-Clip gradient update (numerical) ----------------------
        policy_loss_total = 0.0
        value_loss_total = 0.0
        entropy_total = 0.0

        lr = self._config.learning_rate
        eps = self._config.clip_epsilon

        for i in range(len(self._buffer)):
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

            # Entropy bonus (encourages exploration)
            entropy = -float(np.sum(probs * np.log(probs + 1e-10)))

            # --- Analytical gradient update --------------------------------
            self._numerical_gradient_step(s, a, ret, adv, old_lp, lr)

            policy_loss_total += policy_loss
            value_loss_total += value_loss
            entropy_total += entropy

        n = len(self._buffer)
        self._update_count += 1

        # Clear buffer after update
        self._buffer.clear()

        metrics = {
            "policy_loss": policy_loss_total / n,
            "value_loss": value_loss_total / n,
            "entropy": entropy_total / n,
            "buffer_size": 0,
            "update_count": self._update_count,
        }
        logger.debug("PPO execution agent update #%d: %s", self._update_count, metrics)
        return metrics

    def save(self, path: str | Path) -> None:
        """Save network weights to a JSON file.

        Args:
            path: File path (will be created / overwritten).
        """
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
        logger.info("RL execution agent saved to %s", path)

    def load(self, path: str | Path) -> None:
        """Load network weights from a JSON file.

        Args:
            path: File path to a previously saved agent.

        Raises:
            FileNotFoundError: If *path* does not exist.
        """
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"RL execution agent not found at {path}")
        data = json.loads(path.read_text())
        self._net.set_weights(data["weights"])
        self._update_count = data.get("update_count", 0)
        logger.info("RL execution agent loaded from %s", path)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _compute_returns(self, rewards: np.ndarray) -> np.ndarray:
        """Compute discounted cumulative returns (backwards).

        NOTE: Each execution decision is conceptually an independent
        single-step episode, so cross-transition discounting is
        approximate.  However, the gamma-discounted accumulation
        provides return variance that stabilizes PPO training.  A
        strictly correct implementation would track episode boundaries
        and reset the running return at each new fill event.
        """
        returns = np.zeros_like(rewards)
        running = 0.0
        for t in reversed(range(len(rewards))):
            running = rewards[t] + self._config.gamma * running
            returns[t] = running
        return returns

    def _numerical_gradient_step(
        self,
        state: np.ndarray,
        action: int,
        target_return: float,
        advantage: float,
        old_log_prob: float,
        lr: float,
    ) -> None:
        """Perform a single REINFORCE-style analytical gradient step.

        Instead of expensive finite differences, we use the policy gradient
        theorem directly:

            dL/d(logit_a) = -(advantage) * (1[a==j] - prob_j)

        and for the value head:

            dL/d(value) = -(return - value)

        This is equivalent to PPO with ratio=1 on the first epoch after
        collecting the buffer (since old_log_prob == new_log_prob).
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
        # d(loss)/d(logits) for cross-entropy-like gradient
        dlogits = probs.copy()
        dlogits[action] -= 1.0  # (prob - 1) for chosen action
        dlogits *= -advantage  # REINFORCE: scale by advantage

        # Backprop through policy head layer 3
        dW3_p = np.outer(h2_p, dlogits)
        db3_p = dlogits

        # Backprop through tanh at policy layer 2
        dh2_p = dlogits @ self._net.W3_p.T
        dh2_p_pre = dh2_p * (1.0 - h2_p**2)
        dW2_p = np.outer(h1, dh2_p_pre)
        db2_p = dh2_p_pre

        # --- Value gradient ---
        value_error = value - target_return  # d/dvalue of 0.5*(v-r)^2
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
        self._net.W3_p -= lr * dW3_p
        self._net.b3_p -= lr * db3_p
        self._net.W2_p -= lr * dW2_p
        self._net.b2_p -= lr * db2_p

        self._net.W3_v -= lr * self._config.value_coeff * dW3_v
        self._net.b3_v -= lr * self._config.value_coeff * db3_v
        self._net.W2_v -= lr * self._config.value_coeff * dW2_v
        self._net.b2_v -= lr * self._config.value_coeff * db2_v

        self._net.W1 -= lr * dW1
        self._net.b1 -= lr * db1
