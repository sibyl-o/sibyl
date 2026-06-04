"""EXPERIMENTAL — NOT WIRED (2026-06-04).

This module is built but not connected to any production path. Its concern —
cost-aware portfolio rebalancing — is already served by the live
``rebalancing_engine.py`` (RebalancingEngine) + ``equities_value.py``. Do NOT
assume it is validated or exercised beyond its own unit test; re-verify against
the live rebalancers and add integration coverage before wiring it in.

Cost-aware portfolio rebalancing (Garleanu & Pedersen 2013).

Instead of hard turnover constraints, trades toward the optimal portfolio
with cost-proportional dampening:

    w_new = w_old + kappa * (w_target - w_old)

where kappa = alpha_persistence / (alpha_persistence + cost)

This naturally avoids excessive turnover without hard constraints,
trading more aggressively when costs are low relative to alpha
persistence, and less when costs are high.

Reference:
    Garleanu, N. & Pedersen, L.H. (2013). "Dynamic Trading with
    Predictable Returns and Transaction Costs."  Journal of Finance.

Usage:
    rebalancer = CostAwareRebalancer(transaction_cost_bps=10)
    new_weights = rebalancer.rebalance(
        current_weights={"AAPL": 0.08, "MSFT": 0.07},
        target_weights={"AAPL": 0.10, "MSFT": 0.05, "GOOG": 0.08},
    )
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class RebalanceResult:
    """Output of cost-aware rebalancing."""

    weights: dict[str, float]  # ticker -> new weight
    turnover: float  # sum of |w_new - w_old| / 2
    trades_dampened: int  # number of positions dampened
    kappa: float  # effective dampening coefficient


class CostAwareRebalancer:
    """Garleanu-Pedersen cost-proportional rebalancing.

    Attributes:
        transaction_cost_bps: Round-trip transaction cost in basis points.
        alpha_halflife_days: Half-life of the alpha signal in trading days.
            Longer half-life → more aggressive rebalancing (alpha persists).
        min_trade_weight: Minimum position change to execute (avoid dust).
    """

    def __init__(
        self,
        transaction_cost_bps: float = 10.0,
        alpha_halflife_days: float = 63.0,
        min_trade_weight: float = 0.005,
    ) -> None:
        self.transaction_cost_bps = transaction_cost_bps
        self.alpha_halflife_days = alpha_halflife_days
        self.min_trade_weight = min_trade_weight

    def rebalance(
        self,
        current_weights: dict[str, float],
        target_weights: dict[str, float],
        rebalance_interval_days: float = 21.0,
    ) -> RebalanceResult:
        """Compute cost-dampened rebalance toward target.

        Args:
            current_weights: Ticker -> current portfolio weight.
            target_weights: Ticker -> desired portfolio weight.
            rebalance_interval_days: Trading days between rebalances.

        Returns:
            RebalanceResult with dampened weights and diagnostics.
        """
        # Compute kappa: fraction of gap to close per rebalance
        # kappa = 1 - exp(-interval / halflife) * cost_penalty
        import math

        alpha_decay = 1.0 - math.exp(-rebalance_interval_days / self.alpha_halflife_days)
        cost_factor = self.transaction_cost_bps / 10000.0

        # GP formula: kappa = alpha_persistence / (alpha_persistence + cost)
        # alpha_persistence = decay rate * expected alpha magnitude
        # Simplified: kappa scales with how much alpha decays per period
        # relative to cost.  Higher alpha persistence → trade more.
        kappa = alpha_decay / (alpha_decay + cost_factor)
        kappa = max(0.05, min(0.95, kappa))  # Clamp to reasonable range

        # All tickers in either current or target
        all_tickers = set(current_weights.keys()) | set(target_weights.keys())

        new_weights: dict[str, float] = {}
        dampened_count = 0

        for ticker in all_tickers:
            w_old = current_weights.get(ticker, 0.0)
            w_target = target_weights.get(ticker, 0.0)

            gap = w_target - w_old

            if abs(gap) < self.min_trade_weight:
                # Gap too small to trade — keep current weight
                new_weights[ticker] = w_old
                dampened_count += 1
                continue

            # Dampened trade: close kappa fraction of the gap
            w_new = w_old + kappa * gap
            new_weights[ticker] = w_new

            if abs(kappa * gap) < abs(gap):
                dampened_count += 1

        # Normalize weights to sum to ~1 (handle rounding)
        total = sum(new_weights.values())
        if total > 0:
            new_weights = {t: w / total for t, w in new_weights.items()}

        # Remove dust positions
        new_weights = {t: w for t, w in new_weights.items() if abs(w) >= self.min_trade_weight}

        # Compute turnover
        turnover = 0.0
        for ticker in all_tickers:
            w_old = current_weights.get(ticker, 0.0)
            w_new = new_weights.get(ticker, 0.0)
            turnover += abs(w_new - w_old)
        turnover /= 2.0  # One-way turnover

        logger.info(
            "GP rebalance: kappa=%.3f, turnover=%.1f%%, dampened=%d/%d positions",
            kappa,
            turnover * 100,
            dampened_count,
            len(all_tickers),
        )

        return RebalanceResult(
            weights=new_weights,
            turnover=round(turnover, 6),
            trades_dampened=dampened_count,
            kappa=round(kappa, 4),
        )
