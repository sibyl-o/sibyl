"""Thompson sampling strategy selector for multi-armed bandit strategy switching.

Uses Beta(alpha, beta) posteriors per strategy, updated on trade outcomes.
On each selection, samples from all posteriors and picks the strategy
with the highest sample -- balancing exploration vs exploitation.

Reference: Thompson (1933), "On the likelihood that one unknown
probability exceeds another in view of the evidence of two samples."
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class StrategyArm:
    """Beta posterior for a single strategy arm."""

    name: str
    alpha: float = 1.0  # Prior successes + 1
    beta: float = 1.0  # Prior failures + 1
    total_trades: int = 0
    total_wins: int = 0
    gamma: float = 1.0  # Discount factor (1.0 = no decay, <1.0 = geometric)

    @property
    def win_rate(self) -> float:
        """Posterior mean = alpha / (alpha + beta)."""
        return self.alpha / (self.alpha + self.beta)

    @property
    def variance(self) -> float:
        """Posterior variance of Beta distribution."""
        ab = self.alpha + self.beta
        return (self.alpha * self.beta) / (ab * ab * (ab + 1))

    def sample(self, rng: np.random.Generator | None = None) -> float:
        """Draw a single sample from Beta(alpha, beta)."""
        gen = rng or np.random.default_rng()
        return float(gen.beta(self.alpha, self.beta))

    def update(self, reward: bool) -> None:
        """Update posterior with binary outcome.

        When gamma < 1.0, applies geometric discount before adding the new
        observation — recent performance is weighted more heavily.
        """
        self.total_trades += 1
        self.alpha = self.gamma * self.alpha + (1.0 if reward else 0.0)
        self.beta = self.gamma * self.beta + (0.0 if reward else 1.0)
        if reward:
            self.total_wins += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "alpha": self.alpha,
            "beta": self.beta,
            "total_trades": self.total_trades,
            "total_wins": self.total_wins,
            "gamma": self.gamma,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StrategyArm:
        return cls(
            name=d["name"],
            alpha=float(d["alpha"]),
            beta=float(d["beta"]),
            total_trades=int(d.get("total_trades", 0)),
            total_wins=int(d.get("total_wins", 0)),
            gamma=float(d.get("gamma", 1.0)),
        )


class ThompsonStrategySelector:
    """Multi-armed bandit strategy selector using Thompson sampling.

    Each registered strategy maintains a Beta posterior. On selection,
    we sample from all posteriors and pick the strategy with the highest
    sample value. After a trade settles, we update the chosen strategy's
    posterior with the binary reward (profitable or not).

    The selector tracks which strategy generated each contract via an
    internal ``_contract_strategy`` mapping, populated by ``record_trade()``.
    When a settlement event arrives via ``on_settlement()``, it looks up
    the strategy that produced the contract and updates its posterior.

    Usage::

        selector = ThompsonStrategySelector(["directional", "hybrid"])
        name = selector.select()          # Thompson sampling
        selector.record_trade("CONTRACT-123", name)  # Track attribution
        selector.update("directional", reward=True)   # Manual update
        selector.save("strategy_selector.json")
    """

    def __init__(
        self,
        strategy_names: list[str] | None = None,
        arms: list[StrategyArm] | None = None,
        seed: int | None = None,
        gamma: float = 1.0,
    ) -> None:
        self._rng = np.random.default_rng(seed)
        self._arms: dict[str, StrategyArm] = {}
        self._gamma = gamma
        # Maps contract_id -> strategy name for settlement attribution.
        self._contract_strategy: dict[str, str] = {}

        if arms is not None:
            for arm in arms:
                self._arms[arm.name] = arm
        elif strategy_names is not None:
            for name in strategy_names:
                self._arms[name] = StrategyArm(name=name, gamma=gamma)

    @property
    def arms(self) -> dict[str, StrategyArm]:
        """Read-only access to strategy arms."""
        return dict(self._arms)

    @property
    def strategy_names(self) -> list[str]:
        """Names of all registered strategies."""
        return list(self._arms.keys())

    def select(self) -> str:
        """Select a strategy via Thompson sampling.

        Draws one sample from each arm's Beta posterior and returns
        the strategy name with the highest sample.

        Returns:
            Name of the selected strategy.

        Raises:
            ValueError: If no strategies are registered.
        """
        if not self._arms:
            raise ValueError("No strategies registered")

        best_name = ""
        best_sample = -1.0
        for name, arm in self._arms.items():
            s = arm.sample(self._rng)
            if s > best_sample:
                best_sample = s
                best_name = name

        logger.debug(
            "Thompson selected '%s' (sample=%.3f, win_rate=%.3f, trades=%d)",
            best_name,
            best_sample,
            self._arms[best_name].win_rate,
            self._arms[best_name].total_trades,
        )
        return best_name

    def update(self, strategy_name: str, reward: bool) -> None:
        """Update a strategy's posterior with a binary outcome.

        Args:
            strategy_name: Which strategy generated the trade.
            reward: True if trade was profitable (after costs), False otherwise.

        Raises:
            KeyError: If strategy_name is not registered.
        """
        if strategy_name not in self._arms:
            raise KeyError(f"Unknown strategy: {strategy_name}")
        self._arms[strategy_name].update(reward)
        logger.debug(
            "Updated '%s': reward=%s, alpha=%.1f, beta=%.1f, win_rate=%.3f",
            strategy_name,
            reward,
            self._arms[strategy_name].alpha,
            self._arms[strategy_name].beta,
            self._arms[strategy_name].win_rate,
        )

    def record_trade(self, contract_id: str, strategy_name: str) -> None:
        """Record which strategy generated a trade on a contract.

        This mapping is used by ``on_settlement()`` to attribute
        settlement outcomes back to the correct strategy arm.

        Args:
            contract_id: The contract identifier.
            strategy_name: The strategy that generated the trade.
        """
        self._contract_strategy[contract_id] = strategy_name

    def add_strategy(self, name: str, alpha: float = 1.0, beta: float = 1.0) -> None:
        """Register a new strategy arm (or reset an existing one)."""
        self._arms[name] = StrategyArm(name=name, alpha=alpha, beta=beta, gamma=self._gamma)

    def summary(self) -> list[dict[str, Any]]:
        """Return summary stats for all arms, sorted by win rate descending."""
        return sorted(
            [
                {
                    "name": arm.name,
                    "win_rate": round(arm.win_rate, 4),
                    "alpha": arm.alpha,
                    "beta": arm.beta,
                    "total_trades": arm.total_trades,
                    "total_wins": arm.total_wins,
                    "variance": round(arm.variance, 6),
                }
                for arm in self._arms.values()
            ],
            key=lambda x: x["win_rate"],
            reverse=True,
        )

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: Any) -> None:
        """SettlementBus subscriber interface.

        Looks up the strategy that produced the settled contract via the
        internal ``_contract_strategy`` mapping (populated by
        ``record_trade()``). If found, updates the arm's posterior with
        a binary reward (positive realized P&L = success).

        Compatible with ``SettlementEvent`` which has:
          - ``event.contract_id``: contract identifier
          - ``event.realized_pnl_cents``: int (positive = profit)
        """
        try:
            contract_id = event.contract_id
            strategy_name = self._contract_strategy.pop(contract_id, "")
            if not strategy_name or strategy_name not in self._arms:
                return
            reward = event.realized_pnl_cents > 0
            self.update(strategy_name, reward)
        except Exception:
            logger.warning("Thompson selector settlement update failed", exc_info=True)

    # -- Persistence ------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save selector state to JSON."""
        path = Path(path)
        data = {
            "arms": [arm.to_dict() for arm in self._arms.values()],
        }
        path.write_text(json.dumps(data, indent=2))
        logger.info("Saved Thompson selector to %s (%d arms)", path, len(self._arms))

    @classmethod
    def load(cls, path: str | Path, seed: int | None = None) -> ThompsonStrategySelector:
        """Load selector state from JSON."""
        path = Path(path)
        data = json.loads(path.read_text())
        arms = [StrategyArm.from_dict(d) for d in data["arms"]]
        return cls(arms=arms, seed=seed)
