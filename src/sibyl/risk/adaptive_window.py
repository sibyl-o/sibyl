"""Adaptive rolling window selection for risk metrics.

Adjusts window size based on regime state, volatility percentile, and data
staleness.  Stable/low-vol regimes expand the window (more data, smoother
estimates); transition/high-vol regimes contract it (faster adaptation).

Stateless design: :meth:`recommend` takes current conditions and returns a
:class:`WindowRecommendation`.  Integrates with :class:`CVaRGate` and
:class:`VolatilityTracker` as an optional dependency.

Reference: adaptive-window-selection-for-risk-metrics [risk, P3].
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class AdaptiveWindowConfig:
    """Configuration for adaptive window selection."""

    base_window: int = 60
    min_window: int = 20
    max_window: int = 200

    # Regime scaling
    regime_enabled: bool = True
    stable_regime_mult: float = 1.5  # bull/neutral → expand
    transition_regime_mult: float = 0.6  # bear → contract

    # Volatility scaling
    vol_scaling_enabled: bool = True
    vol_low_mult: float = 1.3  # low vol → expand
    vol_high_mult: float = 0.7  # high vol → contract
    vol_low_threshold: float = 0.33
    vol_high_threshold: float = 0.67

    # Staleness decay
    staleness_enabled: bool = True
    staleness_halflife_days: float = 30.0

    def __post_init__(self) -> None:
        if self.min_window < 1:
            raise ValueError(f"min_window must be >= 1, got {self.min_window}")
        if self.max_window < self.min_window:
            raise ValueError(
                f"max_window ({self.max_window}) must be >= min_window ({self.min_window})"
            )
        if self.base_window < self.min_window or self.base_window > self.max_window:
            raise ValueError(
                f"base_window ({self.base_window}) must be in "
                f"[{self.min_window}, {self.max_window}]"
            )
        if not (0.0 <= self.vol_low_threshold <= self.vol_high_threshold <= 1.0):
            raise ValueError(
                f"vol thresholds must satisfy 0 <= low ({self.vol_low_threshold}) "
                f"<= high ({self.vol_high_threshold}) <= 1"
            )
        if self.staleness_halflife_days <= 0:
            raise ValueError(
                f"staleness_halflife_days must be > 0, got {self.staleness_halflife_days}"
            )


@dataclass(frozen=True)
class WindowRecommendation:
    """Result of an adaptive window recommendation."""

    window_size: int
    base_window: int
    regime_mult: float
    vol_mult: float
    staleness_mult: float
    composite_mult: float
    reason: str


class AdaptiveWindowSelector:
    """Stateless adaptive window recommender.

    Combines three independent signals into a composite multiplier
    applied to ``base_window``, then clamps to ``[min_window, max_window]``.

    Parameters
    ----------
    config : AdaptiveWindowConfig | None
        Tunable thresholds.  ``None`` → sensible defaults.
    """

    def __init__(self, config: AdaptiveWindowConfig | None = None) -> None:
        self.config = config or AdaptiveWindowConfig()

    def recommend(
        self,
        *,
        regime: str | None = None,
        vol_percentile: float | None = None,
        data_age_days: float | None = None,
    ) -> WindowRecommendation:
        """Recommend a window size given current conditions.

        Parameters
        ----------
        regime : str | None
            Current regime label (e.g. ``"bull"``, ``"neutral"``, ``"bear"``).
            ``None`` → no regime adjustment.
        vol_percentile : float | None
            Volatility percentile in ``[0, 1]``.  ``None`` → no vol adjustment.
        data_age_days : float | None
            Age of most recent data in days.  ``None`` → no staleness adjustment.

        Returns
        -------
        WindowRecommendation
            Recommended window size with decomposed multipliers.
        """
        cfg = self.config

        r_mult = self._regime_multiplier(regime)
        v_mult = self._vol_multiplier(vol_percentile)
        s_mult = self._staleness_multiplier(data_age_days)

        composite = r_mult * v_mult * s_mult
        raw = cfg.base_window * composite
        clamped = max(cfg.min_window, min(cfg.max_window, round(raw)))

        parts: list[str] = []
        if r_mult != 1.0:
            parts.append(f"regime={regime}→{r_mult:.2f}x")
        if v_mult != 1.0:
            parts.append(f"vol_pct={vol_percentile:.2f}→{v_mult:.2f}x")
        if s_mult != 1.0:
            parts.append(f"age={data_age_days:.1f}d→{s_mult:.2f}x")
        reason = "; ".join(parts) if parts else "base_window (no adjustments)"

        return WindowRecommendation(
            window_size=clamped,
            base_window=cfg.base_window,
            regime_mult=r_mult,
            vol_mult=v_mult,
            staleness_mult=s_mult,
            composite_mult=composite,
            reason=reason,
        )

    def _regime_multiplier(self, regime: str | None) -> float:
        """Expand window in stable regimes, contract in transitions."""
        if regime is None or not self.config.regime_enabled:
            return 1.0
        label = regime.lower()
        if label in ("bull", "neutral", "stable"):
            return self.config.stable_regime_mult
        if label in ("bear", "crisis", "transition"):
            return self.config.transition_regime_mult
        return 1.0

    def _vol_multiplier(self, vol_percentile: float | None) -> float:
        """Expand window in low-vol, contract in high-vol."""
        if vol_percentile is None or not self.config.vol_scaling_enabled:
            return 1.0
        if vol_percentile <= self.config.vol_low_threshold:
            return self.config.vol_low_mult
        if vol_percentile >= self.config.vol_high_threshold:
            return self.config.vol_high_mult
        return 1.0

    def _staleness_multiplier(self, data_age_days: float | None) -> float:
        """Contract window when data is stale (exponential decay)."""
        if data_age_days is None or not self.config.staleness_enabled:
            return 1.0
        if data_age_days <= 0:
            return 1.0
        # Decay: mult = exp(-ln(2) * age / halflife), clamped to [0.5, 1.0]
        hl = self.config.staleness_halflife_days
        raw = math.exp(-math.log(2) * data_age_days / hl)
        return max(0.5, min(1.0, raw))
