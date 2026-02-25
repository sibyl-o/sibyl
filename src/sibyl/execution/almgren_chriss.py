"""Almgren-Chriss (2001) optimal execution scheduler.

Computes the closed-form optimal liquidation trajectory that minimises
expected execution cost plus a risk-aversion-weighted cost variance:

    obj = E[cost] + lambda * Var[cost]

The optimal remaining holdings at step *k* follow a hyperbolic sine
schedule:

    x_k = Q * sinh(kappa * (N - k) * tau) / sinh(kappa * N * tau)

where:

    tau   = 1 / N           (time step as fraction of total horizon)
    kappa = sqrt(lambda * sigma^2 / eta)   (urgency parameter)

Special cases:

* Risk-neutral (lambda -> 0): trajectory degenerates to TWAP (equal
  splits across all steps).
* Single step (N = 1): trade everything at once.
* Q = 0: empty schedule.

Usage::

    from sibyl.execution.almgren_chriss import (
        AlmgrenChrissConfig,
        AlmgrenChrissScheduler,
    )

    scheduler = AlmgrenChrissScheduler(AlmgrenChrissConfig(risk_aversion=1e-4))
    slices = scheduler.schedule(total_quantity=100, n_steps=10)
    for s in slices:
        print(f"Step {s.step}: trade {s.quantity}, remaining {s.remaining}")
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# Threshold below which kappa*N*tau is considered "small" and we fall
# back to TWAP (linear interpolation) to avoid sinh(~0)/sinh(~0) noise.
_KAPPA_SMALL = 1e-12


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class AlmgrenChrissConfig:
    """Parameters for the Almgren-Chriss optimal execution scheduler."""

    risk_aversion: float = 1e-6       # lambda: risk penalty weight
    temporary_impact: float = 0.01    # eta: temporary impact coefficient
    permanent_impact: float = 0.001   # gamma: permanent impact coefficient
    volatility: float = 0.02          # sigma: asset volatility
    n_steps: int = 10                 # default number of execution slices


# ---------------------------------------------------------------------------
# TradeSlice
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TradeSlice:
    """A single step in the optimal execution schedule."""

    step: int              # 0-indexed step number
    time_fraction: float   # elapsed time fraction at the *end* of this step
    quantity: float        # contracts to trade at this step
    cumulative: float      # total traded so far (including this step)
    remaining: float       # remaining after this step


# ---------------------------------------------------------------------------
# AlmgrenChrissScheduler
# ---------------------------------------------------------------------------


class AlmgrenChrissScheduler:
    """Almgren-Chriss closed-form optimal execution scheduler.

    Given a total quantity *Q* to liquidate, computes an *N*-step
    schedule that minimises ``E[cost] + lambda * Var[cost]``.
    """

    def __init__(self, config: AlmgrenChrissConfig | None = None) -> None:
        self._config = config or AlmgrenChrissConfig()

    # ---- public interface --------------------------------------------------

    def schedule(
        self, total_quantity: int, n_steps: int | None = None,
    ) -> list[TradeSlice]:
        """Compute the optimal execution schedule.

        Args:
            total_quantity: Total contracts to trade (positive = sell).
            n_steps: Override the default number of slices.

        Returns:
            List of :class:`TradeSlice` objects, one per step.
        """
        Q = total_quantity
        N = n_steps if n_steps is not None else self._config.n_steps

        if Q == 0 or N <= 0:
            return []

        if N == 1:
            return [
                TradeSlice(
                    step=0,
                    time_fraction=1.0,
                    quantity=float(Q),
                    cumulative=float(Q),
                    remaining=0.0,
                ),
            ]

        # Compute continuous (real-valued) remaining holdings via sinh.
        holdings = self._optimal_holdings(Q, N)  # length N+1: x_0=Q .. x_N=0

        # Raw (continuous) trade sizes: n_k = x_{k-1} - x_{k}
        raw_trades = np.diff(-holdings)  # x_{k-1} - x_k for k=1..N
        # Note: np.diff(holdings) = x_k - x_{k-1}, we want the negation.

        # Integer rounding: round each trade, then fix the last step to
        # ensure the sum equals total_quantity exactly.
        int_trades = np.round(raw_trades).astype(int)
        residual = Q - int(np.sum(int_trades))
        int_trades[-1] += residual

        # Build slices.
        tau = 1.0 / N
        slices: list[TradeSlice] = []
        cumulative = 0.0

        for k in range(N):
            qty = float(int_trades[k])
            cumulative += qty
            remaining = float(Q) - cumulative
            slices.append(
                TradeSlice(
                    step=k,
                    time_fraction=(k + 1) * tau,
                    quantity=qty,
                    cumulative=cumulative,
                    remaining=remaining,
                ),
            )

        return slices

    def expected_cost(self, total_quantity: int) -> float:
        """Expected execution cost (permanent impact + temporary impact).

        E[cost] = 0.5 * gamma * Q^2 + eta * sum(n_k^2 / tau)
        """
        Q = total_quantity
        if Q == 0:
            return 0.0

        N = self._config.n_steps
        if N <= 0:
            return 0.0

        gamma = self._config.permanent_impact
        eta = self._config.temporary_impact
        tau = 1.0 / N

        holdings = self._optimal_holdings(Q, N)
        trades = np.diff(-holdings)  # n_k = x_{k-1} - x_k

        permanent = 0.5 * gamma * Q * Q
        temporary = eta * float(np.sum(trades ** 2)) / tau

        return permanent + temporary

    def cost_variance(self, total_quantity: int) -> float:
        """Variance of execution cost.

        Var[cost] = sigma^2 * tau * sum(x_k^2)  for k=1..N
        """
        Q = total_quantity
        if Q == 0:
            return 0.0

        N = self._config.n_steps
        if N <= 0:
            return 0.0

        sigma = self._config.volatility
        tau = 1.0 / N

        holdings = self._optimal_holdings(Q, N)
        # x_k for k=1..N (exclude x_0 = Q; we sum the post-trade holdings)
        x_post = holdings[1:]

        return sigma * sigma * tau * float(np.sum(x_post ** 2))

    def objective(self, total_quantity: int) -> float:
        """Objective value: E[cost] + lambda * Var[cost]."""
        return (
            self.expected_cost(total_quantity)
            + self._config.risk_aversion * self.cost_variance(total_quantity)
        )

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save scheduler configuration to JSON."""
        data = {"config": asdict(self._config)}
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> AlmgrenChrissScheduler:
        """Load scheduler configuration from JSON."""
        p = Path(path)
        raw = json.loads(p.read_text())
        config = AlmgrenChrissConfig(**raw["config"])
        return cls(config)

    # ---- internals ---------------------------------------------------------

    def _optimal_holdings(self, Q: int, N: int) -> np.ndarray:
        """Compute optimal remaining holdings x_0..x_N.

        x_0 = Q, x_N = 0.

        x_k = Q * sinh(kappa * (N - k) * tau) / sinh(kappa * N * tau)
        """
        lam = self._config.risk_aversion
        sigma = self._config.volatility
        eta = self._config.temporary_impact
        tau = 1.0 / N

        # kappa = sqrt(lambda * sigma^2 / eta)
        if eta <= 0:
            # Degenerate: no temporary impact → TWAP
            return self._twap_holdings(Q, N)

        kappa_sq = lam * sigma * sigma / eta
        if kappa_sq < 0:
            return self._twap_holdings(Q, N)

        kappa = math.sqrt(kappa_sq)
        knt = kappa * N * tau  # = kappa (since tau = 1/N)

        if knt < _KAPPA_SMALL:
            # Risk-neutral limit: linear interpolation (TWAP)
            return self._twap_holdings(Q, N)

        holdings = np.empty(N + 1)
        holdings[0] = float(Q)
        denom = math.sinh(knt)

        for k in range(1, N + 1):
            holdings[k] = Q * math.sinh(kappa * (N - k) * tau) / denom

        # Force exact boundary: x_N = 0
        holdings[N] = 0.0

        return holdings

    @staticmethod
    def _twap_holdings(Q: int, N: int) -> np.ndarray:
        """Linear (TWAP) holdings: x_k = Q * (N - k) / N."""
        holdings = np.empty(N + 1)
        for k in range(N + 1):
            holdings[k] = Q * (N - k) / N
        return holdings
