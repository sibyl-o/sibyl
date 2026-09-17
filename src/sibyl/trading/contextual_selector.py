"""Contextual bandit strategy selector using LinUCB.

Extends ThompsonStrategySelector with context-aware selection via
disjoint LinUCB (Li et al., 2010). Each strategy arm maintains a
d*d matrix A and d*1 vector b. The UCB score for each arm is:

    theta = A_inv @ b
    ucb = theta^T @ x + alpha * sqrt(x^T @ A_inv @ x)

Falls back to pure Thompson sampling when context is unavailable.

Context features (7-dim):
    [spread_pct, vol, time_to_expiry_hours, depth_ratio,
     regime_state, domain_id, recent_win_rate]

Reference: Li et al. (2010), "A Contextual-Bandit Approach to
Personalized News Article Recommendation."
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.trading.thompson_selector import StrategyArm, ThompsonStrategySelector

logger = logging.getLogger(__name__)

# Ordered list of context features.  ``_build_context_vector`` reads
# values from a dict in this order.
CONTEXT_FEATURES = [
    "spread_pct",
    "vol",
    "time_to_expiry_hours",
    "depth_ratio",
    "regime_state",
    "domain_id",
    "recent_win_rate",
]

# Default values for features that may be missing from context dicts.
_FEATURE_DEFAULTS: dict[str, float] = {
    "spread_pct": 0.0,
    "vol": 0.0,
    "time_to_expiry_hours": 0.0,
    "depth_ratio": 0.0,
    "regime_state": 1.0,  # Neutral regime
    "domain_id": 0.0,
    "recent_win_rate": 0.5,  # 50% baseline
}


@dataclass
class ContextualBanditConfig:
    """Configuration for contextual bandit selector."""

    alpha: float = 1.0  # UCB exploration parameter
    context_dim: int = 7  # Number of context features
    fallback_to_thompson: bool = True  # Use Thompson when no context
    min_context_updates: int = 10  # Minimum updates before using LinUCB


@dataclass
class LinUCBArm:
    """Per-arm LinUCB state: A matrix and b vector.

    ``A`` is a ``d x d`` matrix (initialized to identity) and ``b`` is a
    ``d x 1`` vector (initialized to zeros).  Together they form a
    regularized least-squares estimator: ``theta = A_inv @ b``.
    """

    name: str
    A: np.ndarray  # d x d, initialized to identity
    b: np.ndarray  # d x 1, initialized to zeros
    n_updates: int = 0

    @classmethod
    def create(cls, name: str, d: int) -> LinUCBArm:
        """Create a fresh arm with identity A and zero b."""
        return cls(
            name=name,
            A=np.eye(d, dtype=np.float64),
            b=np.zeros((d, 1), dtype=np.float64),
            n_updates=0,
        )

    @property
    def theta(self) -> np.ndarray:
        """Estimated parameter vector: A_inv @ b."""
        return np.linalg.solve(self.A, self.b)

    def ucb_score(self, x: np.ndarray, alpha: float) -> float:
        """Compute UCB score for context vector *x* (d x 1).

        ``score = theta^T @ x + alpha * sqrt(x^T @ A_inv @ x)``
        """
        A_inv = np.linalg.solve(self.A, np.eye(self.A.shape[0]))
        theta = A_inv @ self.b
        exploit = (x.T @ theta).item()
        explore = alpha * np.sqrt((x.T @ A_inv @ x).item())
        return float(exploit + explore)

    def update(self, x: np.ndarray, reward: float) -> None:
        """Rank-1 update: ``A += x @ x^T``, ``b += reward * x``."""
        self.A += x @ x.T
        self.b += reward * x
        self.n_updates += 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-friendly dictionary."""
        return {
            "name": self.name,
            "A": self.A.tolist(),
            "b": self.b.tolist(),
            "n_updates": self.n_updates,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> LinUCBArm:
        """Deserialize from a dictionary."""
        return cls(
            name=d["name"],
            A=np.array(d["A"], dtype=np.float64),
            b=np.array(d["b"], dtype=np.float64),
            n_updates=d.get("n_updates", 0),
        )


class ContextualStrategySelector(ThompsonStrategySelector):
    """LinUCB-based strategy selector with Thompson fallback.

    Extends :class:`ThompsonStrategySelector`:

    - When *context* is provided and there are enough updates: uses
      LinUCB to select the strategy with the highest UCB score.
    - When *context* is ``None`` or there are too few updates: falls
      back to Thompson sampling.
    - ``update()`` always updates both the LinUCB arm **and** the
      Thompson posterior so either path stays warm.

    Usage::

        selector = ContextualStrategySelector(["directional", "hybrid"])
        ctx = {"spread_pct": 0.05, "vol": 0.02}
        name = selector.select(context=ctx)
        selector.update(name, reward=True, context=ctx)
        selector.save("contextual_selector.json")
    """

    def __init__(
        self,
        strategy_names: list[str] | None = None,
        arms: list[StrategyArm] | None = None,
        linucb_arms: list[LinUCBArm] | None = None,
        config: ContextualBanditConfig | None = None,
        seed: int | None = None,
    ) -> None:
        super().__init__(strategy_names=strategy_names, arms=arms, seed=seed)
        self._config = config or ContextualBanditConfig()
        self._linucb_arms: dict[str, LinUCBArm] = {}
        # Maps contract_id -> context dict for deferred LinUCB settlement updates.
        self._contract_context: dict[str, dict[str, float]] = {}
        self._ambiguous_contracts: set[str] = set()

        if linucb_arms is not None:
            for arm in linucb_arms:
                self._linucb_arms[arm.name] = arm
        else:
            # Initialize from strategy names already registered in parent
            for name in self.strategy_names:
                self._linucb_arms[name] = LinUCBArm.create(name, self._config.context_dim)

    # -- Selection ------------------------------------------------------------

    def select(self, context: dict[str, float] | None = None) -> str:  # type: ignore[override]
        """Select strategy using LinUCB if context available, else Thompson.

        Args:
            context: Dict with keys from :data:`CONTEXT_FEATURES`.  Missing
                keys are imputed with sensible defaults.  If ``None``, falls
                back to Thompson sampling.

        Returns:
            Name of selected strategy.
        """
        if context is None:
            return super().select()

        if not self._config.fallback_to_thompson:
            # Even with context, caller disabled fallback -- but we still
            # need enough data to do LinUCB sensibly.
            pass

        # Check if we have enough data for LinUCB
        total_updates = sum(a.n_updates for a in self._linucb_arms.values())
        if total_updates < self._config.min_context_updates:
            return super().select()

        # Build context vector
        x = self._build_context_vector(context)

        # LinUCB selection
        best_name = ""
        best_score = float("-inf")
        for name, arm in self._linucb_arms.items():
            score = arm.ucb_score(x, self._config.alpha)
            if score > best_score:
                best_score = score
                best_name = name

        logger.debug(
            "LinUCB selected '%s' (ucb=%.3f, updates=%d)",
            best_name,
            best_score,
            self._linucb_arms[best_name].n_updates,
        )
        return best_name

    # -- Update ---------------------------------------------------------------

    def update(  # type: ignore[override]
        self,
        strategy_name: str,
        reward: bool,
        context: dict[str, float] | None = None,
    ) -> None:
        """Update both Thompson posterior and LinUCB arm.

        Args:
            strategy_name: Which strategy was used.
            reward: True if trade was profitable.
            context: Market context at time of trade (for LinUCB update).
        """
        # Always update Thompson posterior
        super().update(strategy_name, reward)

        # Update LinUCB if context available
        if context is not None and strategy_name in self._linucb_arms:
            x = self._build_context_vector(context)
            r = 1.0 if reward else 0.0
            self._linucb_arms[strategy_name].update(x, r)

    def add_strategy(self, name: str, alpha: float = 1.0, beta: float = 1.0) -> None:
        """Register a new strategy arm (Thompson + LinUCB)."""
        super().add_strategy(name, alpha, beta)
        if name not in self._linucb_arms:
            self._linucb_arms[name] = LinUCBArm.create(name, self._config.context_dim)

    # -- Context helpers ------------------------------------------------------

    def _build_context_vector(self, context: dict[str, float]) -> np.ndarray:
        """Convert context dict to d x 1 numpy array.

        Features (in order)::

            spread_pct, vol, time_to_expiry_hours, depth_ratio,
            regime_state, domain_id, recent_win_rate
        """
        features = [
            context.get(feat, _FEATURE_DEFAULTS.get(feat, 0.0)) for feat in CONTEXT_FEATURES
        ]
        return np.array(features, dtype=np.float64).reshape(-1, 1)

    # -- SettlementBus subscriber ---------------------------------------------

    def on_settlement(self, event: Any) -> None:
        """Extended settlement handler with context tracking.

        Delegates to the parent Thompson handler **and** performs a
        LinUCB update if context was stored for this contract via
        :meth:`record_trade_with_context`.
        """
        # One contract-level PnL cannot be attributed to two filled arms.
        # Keep such rewards unscored instead of assigning the entire book to the
        # last fill. Measurement-only events are not execution rewards.
        contract_id = getattr(event, "contract_id", "")
        quantity = getattr(event, "quantity", None)
        if (
            type(quantity) is not int
            or quantity <= 0
            or type(getattr(event, "realized_pnl_cents", None)) is not int
        ):
            return  # Record-only/synthetic PnL cannot consume real fill context.
        if contract_id in self._ambiguous_contracts:
            self._ambiguous_contracts.discard(contract_id)
            self._contract_context.pop(contract_id, None)
            self._contract_strategy.pop(contract_id, None)
            return
        # Read context and strategy name BEFORE calling super(), because
        # the parent's on_settlement() pops contract_id from
        # _contract_strategy.
        try:
            contract_id = event.contract_id
            ctx = self._contract_context.pop(contract_id, None)
            strategy_name = self._contract_strategy.get(contract_id, "")
        except Exception:
            ctx = None
            strategy_name = ""

        # Delegate to parent Thompson handler (pops _contract_strategy)
        super().on_settlement(event)

        # Also update LinUCB if we have stored context
        try:
            if ctx is not None and strategy_name in self._linucb_arms:
                reward = event.realized_pnl_cents > 0
                x = self._build_context_vector(ctx)
                r = 1.0 if reward else 0.0
                self._linucb_arms[strategy_name].update(x, r)
        except Exception:
            logger.debug("Contextual selector settlement update failed", exc_info=True)

    def record_trade_with_context(
        self,
        contract_id: str,
        strategy_name: str,
        context: dict[str, float],
    ) -> None:
        """Record trade with context for later LinUCB update on settlement.

        This calls :meth:`record_trade` for Thompson attribution **and**
        stores the context dict so that :meth:`on_settlement` can perform
        a deferred LinUCB update.
        """
        previous = self._contract_strategy.get(contract_id)
        if previous is not None and previous != strategy_name:
            self._ambiguous_contracts.add(contract_id)
            self._contract_context.pop(contract_id, None)
            return
        self.record_trade(contract_id, strategy_name)
        self._contract_context.setdefault(contract_id, dict(context))

    # -- Persistence ----------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save both Thompson and LinUCB state."""
        path = Path(path)
        data = {
            "arms": [arm.to_dict() for arm in self._arms.values()],
            "linucb_arms": [arm.to_dict() for arm in self._linucb_arms.values()],
            "config": {
                "alpha": self._config.alpha,
                "context_dim": self._config.context_dim,
                "fallback_to_thompson": self._config.fallback_to_thompson,
                "min_context_updates": self._config.min_context_updates,
            },
        }
        path.write_text(json.dumps(data, indent=2))
        logger.info(
            "Saved contextual selector to %s (%d arms, %d LinUCB arms)",
            path,
            len(self._arms),
            len(self._linucb_arms),
        )

    @classmethod
    def load(cls, path: str | Path, seed: int | None = None) -> ContextualStrategySelector:
        """Load both Thompson and LinUCB state."""
        path = Path(path)
        data = json.loads(path.read_text())
        thompson_arms = [StrategyArm.from_dict(d) for d in data["arms"]]
        linucb_arms = [LinUCBArm.from_dict(d) for d in data.get("linucb_arms", [])]
        config_data = data.get("config", {})
        config = ContextualBanditConfig(
            alpha=config_data.get("alpha", 1.0),
            context_dim=config_data.get("context_dim", 7),
            fallback_to_thompson=config_data.get("fallback_to_thompson", True),
            min_context_updates=config_data.get("min_context_updates", 10),
        )
        return cls(
            arms=thompson_arms,
            linucb_arms=linucb_arms,
            config=config,
            seed=seed,
        )

    # -- Summary --------------------------------------------------------------

    def summary(self) -> list[dict[str, Any]]:
        """Extended summary with LinUCB stats."""
        base = super().summary()
        for entry in base:
            name = entry["name"]
            if name in self._linucb_arms:
                entry["linucb_updates"] = self._linucb_arms[name].n_updates
        return base
