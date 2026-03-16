"""Fundamental-momentum interaction feature calculator.

Computes interaction features combining fundamental ratios (P/E, P/B, ROE,
dividend yield) with price momentum at multiple horizons. Value-momentum
interaction is a classic alpha signal in cross-sectional equity models.

Academic basis:
    Asness (1997) — The interaction of value and momentum strategies.
    Fama & French (1993/2015) — Value factor (HML) construction.
    Jegadeesh & Titman (1993) — Momentum factor returns.

Usage::

    calc = FundamentalMomentumCalculator()
    interactions = calc.compute_interactions(
        fundamentals={"pe": 15.0, "pb": 1.2, "roe": 0.18, "dividend_yield": 0.025},
        momentum={"mom_21": 0.03, "mom_63": 0.08, "mom_126": 0.12, "mom_252": 0.20},
    )
    spread = calc.value_momentum_spread(pe_zscore=-1.2, mom_12m_zscore=0.8)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_EPSILON = 1e-8


@dataclass(frozen=True)
class FundamentalMomentumConfig:
    """Configuration for fundamental-momentum interaction features.

    Attributes:
        momentum_windows: Trading-day windows for momentum returns (1m, 3m, 6m, 12m).
        fundamental_ratios: Fundamental ratio names to use.
        z_score_lookback: Cross-sectional lookback for z-score normalization.
        interaction_method: How to combine z-scores: "product", "ratio", or "residual".
    """

    momentum_windows: tuple[int, ...] = (21, 63, 126, 252)
    fundamental_ratios: tuple[str, ...] = ("pe", "pb", "roe", "dividend_yield")
    z_score_lookback: int = 252
    interaction_method: str = "product"


@dataclass
class FMInteractionResult:
    """Point-in-time fundamental-momentum interaction for a single ticker/date.

    Attributes:
        ticker: Equity ticker symbol.
        date: Date string (YYYY-MM-DD).
        interactions: Mapping of feature names to interaction values.
        value_momentum_spread: Composite value-momentum signal.
        n_valid_features: Number of non-NaN interaction features produced.
    """

    ticker: str
    date: str
    interactions: dict[str, float]
    value_momentum_spread: float
    n_valid_features: int


class FundamentalMomentumCalculator:
    """Compute cross-sectional fundamental-momentum interaction features."""

    def __init__(self, config: FundamentalMomentumConfig | None = None) -> None:
        self._config = config or FundamentalMomentumConfig()

    @property
    def config(self) -> FundamentalMomentumConfig:
        return self._config

    def z_score_normalize(self, values: np.ndarray) -> np.ndarray:
        """Cross-sectional z-score: (x - mean) / std.

        Returns zeros when std is zero or array has fewer than 2 elements.
        NaN inputs propagate as NaN in the output.
        """
        values = np.asarray(values, dtype=float)
        valid = values[~np.isnan(values)]
        if len(valid) < 2:
            return np.where(np.isnan(values), np.nan, 0.0)
        mu = np.nanmean(values)
        sigma = np.nanstd(values, ddof=0)
        if sigma < _EPSILON:
            return np.asarray(np.where(np.isnan(values), np.nan, 0.0))
        return np.asarray((values - mu) / sigma)

    def compute_interactions(
        self,
        fundamentals: dict[str, float],
        momentum: dict[str, float],
    ) -> dict[str, float]:
        """Compute pairwise interaction features between fundamentals and momentum.

        Args:
            fundamentals: Mapping of ratio name to z-scored value
                (e.g. {"pe": -1.2, "pb": 0.5, ...}).
            momentum: Mapping of momentum label to z-scored value
                (e.g. {"mom_21": 0.3, "mom_252": 1.1}).

        Returns:
            Dict of interaction feature names to values.
        """
        method = self._config.interaction_method
        result: dict[str, float] = {}

        for ratio in self._config.fundamental_ratios:
            f_val = fundamentals.get(ratio)
            if f_val is None or np.isnan(f_val):
                continue
            for window in self._config.momentum_windows:
                mom_key = f"mom_{window}"
                m_val = momentum.get(mom_key)
                if m_val is None or np.isnan(m_val):
                    continue
                key = f"{ratio}_x_mom_{window}"
                result[key] = self._interact(f_val, m_val, method)

        return result

    def _interact(self, f_val: float, m_val: float, method: str) -> float:
        """Apply the configured interaction method to two z-scored values."""
        if method == "product":
            return f_val * m_val
        if method == "ratio":
            return f_val / (m_val + _EPSILON)
        if method == "residual":
            # Residual of m_val regressed on f_val: m - beta*f
            # For a single pair, beta = corr * (std_m/std_f).  With z-scores
            # (std=1 by construction) the OLS slope simplifies to the
            # projection coefficient f_val itself, giving residual = m - f.
            return m_val - f_val
        raise ValueError(f"Unknown interaction method: {method}")

    def value_momentum_spread(self, pe_zscore: float, mom_12m_zscore: float) -> float:
        """Composite value-momentum spread: -z(PE) + z(mom_252).

        Cheap stocks (low PE, negative z-score) with positive momentum
        produce a large positive spread.
        """
        return -pe_zscore + mom_12m_zscore

    def batch_compute(self, df: pd.DataFrame) -> pd.DataFrame:
        """Compute interaction features for a cross-sectional DataFrame.

        Expects columns matching ``fundamental_ratios`` and
        ``mom_{window}`` for each configured window.  Values are
        z-score-normalized cross-sectionally before interaction.

        Returns a copy of *df* with additional interaction columns and
        a ``vm_spread`` column.
        """
        out = df.copy()
        ratios = list(self._config.fundamental_ratios)
        mom_cols = [f"mom_{w}" for w in self._config.momentum_windows]

        # Z-score normalize each column cross-sectionally
        z: dict[str, np.ndarray] = {}
        for col in ratios + mom_cols:
            if col in out.columns:
                z[col] = self.z_score_normalize(out[col].values)
            else:
                z[col] = np.full(len(out), np.nan)

        # Compute interactions
        method = self._config.interaction_method
        for ratio in ratios:
            for window in self._config.momentum_windows:
                mom_col = f"mom_{window}"
                feat_name = f"{ratio}_x_mom_{window}"
                f_arr = z.get(ratio, np.full(len(out), np.nan))
                m_arr = z.get(mom_col, np.full(len(out), np.nan))
                out[feat_name] = self._interact_arrays(f_arr, m_arr, method)

        # Value-momentum spread: -z(PE) + z(mom_252)
        pe_z = z.get("pe", np.full(len(out), np.nan))
        mom252_z = z.get("mom_252", np.full(len(out), np.nan))
        out["vm_spread"] = -pe_z + mom252_z

        return out

    def _interact_arrays(self, f_arr: np.ndarray, m_arr: np.ndarray, method: str) -> np.ndarray:
        """Vectorised interaction for arrays."""
        if method == "product":
            return np.asarray(f_arr * m_arr)
        if method == "ratio":
            return np.asarray(f_arr / (m_arr + _EPSILON))
        if method == "residual":
            return np.asarray(m_arr - f_arr)
        raise ValueError(f"Unknown interaction method: {method}")
