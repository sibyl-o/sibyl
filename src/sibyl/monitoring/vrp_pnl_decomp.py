"""Ahmad-Wilmott VRP P&L decomposition.

Decomposes variance swap P&L into: P&L = Σ (σ_imp² - σ_real²) × 0.5 × Γ × S² × δt

Also computes minimum edge via Leland (1985) rule: 1bp transaction cost
= 13bps effective vol → minimum entry = 2× effective cost vol.

Academic basis:
    Ahmad & Wilmott (2005) — Variance swap P&L decomposition.
    Leland (1985) — Transaction cost adjustment to option pricing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VRPDecomposition:
    """Result of Ahmad-Wilmott P&L decomposition."""

    variance_edge_cents: float  # Total σ_imp² - σ_real² term (in cents)
    gamma_pnl_cents: float  # 0.5 × Γ × S² × δt contribution
    total_pnl_cents: float  # Full P&L estimate
    n_periods: int  # Number of time steps in decomposition


class VRPPnLDecomposer:
    """Decompose VRP trade P&L using Ahmad-Wilmott framework.

    For a delta-hedged short vol position, the P&L over period δt:
        δPnL = 0.5 × Γ × S² × (σ_imp² - σ_real²) × δt

    where Γ (gamma) is approximated from the option's moneyness.
    """

    def __init__(self, annualization: float = 252.0) -> None:
        self._annualization = annualization

    def decompose(
        self,
        implied_vols: np.ndarray,
        realized_vols: np.ndarray,
        spot_prices: np.ndarray,
        gamma: float = 0.02,
        dt: float = 1.0 / 252.0,
        notional_cents: int = 10000,
    ) -> VRPDecomposition:
        """Decompose VRP P&L over a series of time periods.

        Args:
            implied_vols: Array of implied vol levels per period (decimal, e.g. 0.20).
            realized_vols: Array of realized vol levels per period (decimal).
            spot_prices: Array of underlying spot prices per period.
            gamma: Option gamma (constant approximation). Default 0.02.
            dt: Time step as fraction of year (1/252 for daily).
            notional_cents: Notional position size in cents.

        Returns:
            VRPDecomposition with variance edge and gamma P&L.
        """
        n = min(len(implied_vols), len(realized_vols), len(spot_prices))
        if n == 0:
            return VRPDecomposition(
                variance_edge_cents=0.0,
                gamma_pnl_cents=0.0,
                total_pnl_cents=0.0,
                n_periods=0,
            )

        iv = np.asarray(implied_vols[:n], dtype=float)
        rv = np.asarray(realized_vols[:n], dtype=float)
        s = np.asarray(spot_prices[:n], dtype=float)

        # Variance edge per period: σ_imp² - σ_real²
        var_edge = iv**2 - rv**2

        # P&L per period: 0.5 × Γ × S² × (σ_imp² - σ_real²) × δt
        period_pnl = 0.5 * gamma * s**2 * var_edge * dt

        # Normalize to cents
        avg_s = float(np.mean(s)) if float(np.mean(s)) > 0 else 1.0
        scale = notional_cents / (avg_s * 100.0)

        variance_edge_total = float(np.sum(var_edge)) * scale
        gamma_pnl_total = float(np.sum(period_pnl)) * scale
        total_pnl = gamma_pnl_total

        return VRPDecomposition(
            variance_edge_cents=round(variance_edge_total, 2),
            gamma_pnl_cents=round(gamma_pnl_total, 2),
            total_pnl_cents=round(total_pnl, 2),
            n_periods=n,
        )

    @staticmethod
    def compute_min_edge(
        transaction_cost_bps: float = 1.0,
        effective_vol_ratio: float = 13.0,
    ) -> float:
        """Compute minimum VRP edge for profitable entry via Leland rule.

        1bp transaction cost ≈ 13bps effective vol.
        Minimum entry edge = 2× effective cost vol (round-trip).

        Args:
            transaction_cost_bps: One-way transaction cost in basis points.
            effective_vol_ratio: Cost-to-vol multiplier (Leland 1985 = 13).

        Returns:
            Minimum VRP edge in vol points needed for profitable entry.
        """
        effective_cost_vol = transaction_cost_bps * effective_vol_ratio / 100.0
        return 2.0 * effective_cost_vol
