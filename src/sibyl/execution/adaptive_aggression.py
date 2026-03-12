"""Adaptive aggression controller for execution style selection.

Selects the optimal execution style based on the trader's edge size
relative to the spread:

- **High edge** (>> spread): Cross the spread immediately (IOC).
  The edge is large enough to absorb the crossing cost. Speed matters
  more than price improvement.

- **Medium edge** (~= spread): Post at best bid/ask (limit).
  The edge covers the half-spread cost but not much more. Try to
  capture the spread rather than pay it.

- **Low edge** (< spread): Post deeper in the book (passive).
  The edge is small; we need price improvement to make the trade
  worthwhile. Accept lower fill probability for better price.

This maps directly to the ``execution_style`` metadata field on
``Signal`` objects, which ``TradeExecutor`` reads to decide order type.

Usage::

    controller = AdaptiveAggressionController(
        AdaptiveAggressionConfig(ioc_edge_threshold=5, passive_edge_threshold=2)
    )
    style = controller.select_style(edge_cents=6, spread_cents=4)
    # → ExecutionStyle.IOC

References:
    Chan, E. (2013). "Algorithmic Trading." Ch.5-6.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

logger = logging.getLogger(__name__)


class ExecutionStyle(StrEnum):
    """Execution aggressiveness level."""

    IOC = "ioc"  # Immediate-or-cancel: cross the spread
    LIMIT_BEST = "limit_best"  # Post at best bid/ask
    PASSIVE = "passive"  # Post deeper for price improvement


@dataclass
class AdaptiveAggressionConfig:
    """Configuration for adaptive aggression controller.

    Edge thresholds determine which execution style is selected.
    Both absolute (cents) and relative (edge/spread ratio) modes
    are supported.

    Attributes:
        ioc_edge_threshold: Min edge (cents) for IOC execution.
        passive_edge_threshold: Max edge (cents) for passive posting.
            Edges between passive and IOC thresholds use limit_best.
        use_relative_mode: If True, thresholds are interpreted as
            edge/spread ratios instead of absolute cents.
        ioc_ratio_threshold: Edge/spread ratio for IOC (relative mode).
        passive_ratio_threshold: Edge/spread ratio for passive (relative mode).
        passive_depth_cents: How many cents deeper to post in passive mode.
    """

    ioc_edge_threshold: int = 5  # cents
    passive_edge_threshold: int = 2  # cents
    use_relative_mode: bool = False
    ioc_ratio_threshold: float = 1.5  # edge/spread >= 1.5 → IOC
    passive_ratio_threshold: float = 0.5  # edge/spread < 0.5 → passive
    passive_depth_cents: int = 2  # post 2 cents deeper in passive mode

    def __post_init__(self) -> None:
        if self.ioc_edge_threshold <= self.passive_edge_threshold:
            raise ValueError(
                f"ioc_edge_threshold ({self.ioc_edge_threshold}) must be "
                f"> passive_edge_threshold ({self.passive_edge_threshold})",
            )
        if self.ioc_ratio_threshold <= self.passive_ratio_threshold:
            raise ValueError(
                f"ioc_ratio_threshold ({self.ioc_ratio_threshold}) must be "
                f"> passive_ratio_threshold ({self.passive_ratio_threshold})",
            )
        if self.passive_depth_cents < 0:
            raise ValueError(
                f"passive_depth_cents must be >= 0, got {self.passive_depth_cents}",
            )


@dataclass(frozen=True, slots=True)
class AggressionDecision:
    """Result of aggression decision.

    Attributes:
        style: Selected execution style.
        edge_cents: Input edge in cents.
        spread_cents: Input spread in cents.
        price_adjustment_cents: Suggested price adjustment from mid.
            Positive for buy (pay above mid), negative for sell.
            In passive mode, this widens the offset for price improvement.
    """

    style: ExecutionStyle
    edge_cents: float
    spread_cents: float
    price_adjustment_cents: int


class AdaptiveAggressionController:
    """Select execution style based on edge size and spread.

    Stateless controller: each call to ``select_style()`` is independent.
    Can be shared across contracts.
    """

    def __init__(
        self,
        config: AdaptiveAggressionConfig | None = None,
    ) -> None:
        self._config = config or AdaptiveAggressionConfig()

    def select_style(
        self,
        edge_cents: float,
        spread_cents: float,
        side: str = "buy",
    ) -> AggressionDecision:
        """Select execution style for a given edge and spread.

        Args:
            edge_cents: Model edge in cents (always positive).
            spread_cents: Current bid-ask spread in cents.
            side: "buy" or "sell" — affects price adjustment sign.

        Returns:
            AggressionDecision with style and price adjustment.
        """
        half_spread = max(1, spread_cents) / 2.0

        if self._config.use_relative_mode:
            style = self._select_relative(edge_cents, spread_cents)
        else:
            style = self._select_absolute(edge_cents)

        # Compute price adjustment from midpoint
        if style == ExecutionStyle.IOC:
            # Cross the spread: pay the full half-spread
            adjustment = int(round(half_spread))
        elif style == ExecutionStyle.PASSIVE:
            # Post deeper: half-spread minus passive depth
            adjustment = max(0, int(round(half_spread)) - self._config.passive_depth_cents)
        else:
            # Limit at best: exactly at the best bid/ask
            adjustment = int(round(half_spread))

        # Sign convention: buy = positive (pay more), sell = negative
        if side == "sell":
            adjustment = -adjustment

        return AggressionDecision(
            style=style,
            edge_cents=edge_cents,
            spread_cents=spread_cents,
            price_adjustment_cents=adjustment,
        )

    def _select_absolute(self, edge_cents: float) -> ExecutionStyle:
        """Select style using absolute edge thresholds."""
        if edge_cents >= self._config.ioc_edge_threshold:
            return ExecutionStyle.IOC
        if edge_cents <= self._config.passive_edge_threshold:
            return ExecutionStyle.PASSIVE
        return ExecutionStyle.LIMIT_BEST

    def _select_relative(
        self,
        edge_cents: float,
        spread_cents: float,
    ) -> ExecutionStyle:
        """Select style using edge/spread ratio thresholds."""
        if spread_cents <= 0:
            # Zero spread: always IOC (free to cross)
            return ExecutionStyle.IOC

        ratio = edge_cents / spread_cents

        if ratio >= self._config.ioc_ratio_threshold:
            return ExecutionStyle.IOC
        if ratio <= self._config.passive_ratio_threshold:
            return ExecutionStyle.PASSIVE
        return ExecutionStyle.LIMIT_BEST
