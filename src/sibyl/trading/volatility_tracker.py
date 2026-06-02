"""EWMA realized-volatility tracker with Kelly scaling output.

Subscribes to :class:`SettlementBus` to accumulate P&L observations.
Exposes :meth:`kelly_scale` which returns a multiplicative factor in
``[min_kelly_scale, 1.0]`` — use it to reduce position sizing when
realized volatility exceeds a target threshold.

Also provides GARCH(1,1)-based vol direction forecast (Item 1.6)
and volatility-targeting leverage (Item 1.7).

Design: When realized vol is at or below ``target_vol``, ``kelly_scale()``
returns 1.0 (no change).  When vol exceeds target, Kelly fraction is
linearly reduced, bottoming out at ``min_kelly_scale``.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

import numpy as np

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.risk.adaptive_window import AdaptiveWindowSelector

logger = logging.getLogger(__name__)


@dataclass
class VolatilityTrackerConfig:
    """Tunables for :class:`VolatilityTracker`."""

    window: int = 50
    halflife: float = 24.0
    target_vol: float = 0.10
    min_kelly_scale: float = 0.3
    enabled: bool = True
    bankroll_cents: int = 10_000  # Bankroll in cents for PnL normalization (default $100)
    garch_refit_interval: int = 20  # Refit GARCH every N return updates
    # 12.1: EGARCH asymmetric volatility
    use_egarch: bool = False
    egarch_gamma: float = -0.05  # Leverage effect coefficient


class VolatilityTracker:
    """EWMA realized volatility from settlement P&L.

    Implements the ``SettlementSubscriber`` protocol (duck-typed).

    Parameters
    ----------
    config : VolatilityTrackerConfig | None
        Tunable thresholds.  ``None`` → sensible defaults.
    """

    def __init__(
        self,
        config: VolatilityTrackerConfig | None = None,
        window_selector: AdaptiveWindowSelector | None = None,
    ) -> None:
        self._config = config or VolatilityTrackerConfig()
        self._window_selector = window_selector

        # Decay factor for EWMA: alpha = 1 - exp(-ln2 / halflife)
        hl = max(self._config.halflife, 1.0)
        self._alpha: float = 1.0 - math.exp(-math.log(2.0) / hl)

        self._pnl_history: deque[float] = deque(maxlen=self._config.window)
        self._ewma_var: float = 0.0
        self._ewma_mean: float = 0.0
        self._n_updates: int = 0
        self._initialized: bool = False

        # GARCH vol direction (Item 1.6)
        self._return_history: deque[float] = deque(maxlen=500)
        self._garch_predictor: object | None = None  # Lazy import
        self._garch_fitted: bool = False
        self._garch_updates_since_fit: int = 0

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        """Ingest a settlement and update EWMA variance estimate."""
        if not self._config.enabled:
            return

        # Normalize PnL: cents → fraction of bankroll
        pnl_frac = event.realized_pnl_cents / max(1, self._config.bankroll_cents)
        self._pnl_history.append(pnl_frac)
        self._n_updates += 1

        if not self._initialized:
            self._ewma_mean = pnl_frac
            self._ewma_var = 0.0
            self._initialized = True
            return

        # 12.1: EGARCH asymmetric volatility
        if self._config.use_egarch:
            vol = self._egarch_update(pnl_frac)
            self._ewma_var = vol**2
            return

        # EWMA update (Welford-style for online variance)
        alpha = self._alpha
        delta = pnl_frac - self._ewma_mean
        self._ewma_mean = (1.0 - alpha) * self._ewma_mean + alpha * pnl_frac
        self._ewma_var = (1.0 - alpha) * (self._ewma_var + alpha * delta * delta)

    # -- Public interface -------------------------------------------------

    @property
    def realized_vol(self) -> float:
        """Current EWMA volatility estimate (std dev)."""
        if self._n_updates < 2:
            return 0.0
        return math.sqrt(max(self._ewma_var, 0.0))

    def kelly_scale(self) -> float:
        """Multiplicative Kelly adjustment in [min_kelly_scale, 1.0].

        Returns 1.0 when realized vol ≤ target_vol.
        Linearly reduces toward min_kelly_scale when vol rises above target.
        Bottoms out at min_kelly_scale when vol ≥ 2× target.
        """
        if not self._config.enabled or self._n_updates < 2:
            return 1.0

        vol = self.realized_vol
        target = self._config.target_vol

        if target <= 0.0 or vol <= target:
            return 1.0

        # Linear interpolation: target → 1.0, 2×target → min_scale
        t = min((vol - target) / target, 1.0)
        return 1.0 - t * (1.0 - self._config.min_kelly_scale)

    def tail_index(self) -> float | None:
        """Estimate tail index nu from excess kurtosis of return history.

        Uses method-of-moments: nu = 6/kappa + 4 for kappa > 0 (Student-t).
        Returns None if insufficient data or kurtosis <= 0 (thin tails).
        """
        if len(self._return_history) < 30:
            return None
        arr = np.array(self._return_history)
        mean = float(np.mean(arr))
        var = float(np.var(arr, ddof=1))
        if var < 1e-12:
            return None
        kurt = float(np.mean((arr - mean) ** 4) / (var**2) - 3.0)
        if kurt <= 0:
            return None
        nu = 6.0 / kurt + 4.0
        return max(2.01, nu)

    def prospect_kelly_scale(self) -> float:
        """Fat-tail Kelly adjustment: min(1.0, (nu-2)/nu).

        For Student-t returns, optimal Kelly fraction is reduced by
        this factor. Returns 1.0 when tail index unavailable or nu > 30.
        """
        nu = self.tail_index()
        if nu is None or nu > 30:
            return 1.0
        return min(1.0, (nu - 2.0) / nu)

    @property
    def n_updates(self) -> int:
        return self._n_updates

    @property
    def is_active(self) -> bool:
        """True when enough data has accumulated for meaningful estimates."""
        return self._n_updates >= 2 and self._config.enabled

    @property
    def effective_window(self) -> int:
        """Current effective window size (may differ from config if adaptive)."""
        return self._pnl_history.maxlen or self._config.window

    def update_window(
        self,
        *,
        regime: str | None = None,
        vol_percentile: float | None = None,
        data_age_days: float | None = None,
    ) -> int:
        """Dynamically resize the PnL deque based on adaptive window recommendation.

        Returns the new effective window size.  No-op if no window_selector
        is configured.
        """
        if self._window_selector is None:
            return self._pnl_history.maxlen or self._config.window

        rec = self._window_selector.recommend(
            regime=regime,
            vol_percentile=vol_percentile,
            data_age_days=data_age_days,
        )
        new_size = rec.window_size

        if new_size != self._pnl_history.maxlen:
            old_data = list(self._pnl_history)
            self._pnl_history = deque(old_data, maxlen=new_size)
            logger.debug(
                "VolatilityTracker window resized %d → %d (%s)",
                len(old_data),
                new_size,
                rec.reason,
            )

        return new_size

    # -- EGARCH asymmetric vol (Cat 12.1) -----------------------------------

    def _egarch_update(self, return_val: float) -> float:
        """EGARCH(1,1) online update for asymmetric volatility.

        ln(sigma_t^2) = omega + alpha*(|eps_{t-1}|/sigma_{t-1} - E[|eps|])
                        + gamma*(eps_{t-1}/sigma_{t-1}) + beta*ln(sigma_{t-1}^2)

        gamma < 0 captures leverage effect (negative returns -> higher vol).
        """
        if self._ewma_var <= 0:
            self._ewma_var = return_val**2
            return math.sqrt(max(self._ewma_var, 1e-20))

        sigma = math.sqrt(self._ewma_var)
        epsilon = return_val / sigma if sigma > 1e-10 else 0.0
        expected_abs = math.sqrt(2.0 / math.pi)  # E[|N(0,1)|]

        omega = -0.1
        alpha = 0.15
        beta = 0.95
        gamma = self._config.egarch_gamma

        ln_var = (
            omega
            + alpha * (abs(epsilon) - expected_abs)
            + gamma * epsilon
            + beta * math.log(max(self._ewma_var, 1e-20))
        )

        self._ewma_var = math.exp(ln_var)
        return math.sqrt(self._ewma_var)

    # -- GARCH vol direction (Item 1.6) ------------------------------------

    def update_returns(self, log_return: float) -> None:
        """Ingest a log return for GARCH fitting.

        Refits the GARCH model every ``garch_refit_interval`` updates.
        """
        self._return_history.append(log_return)
        self._garch_updates_since_fit += 1

        if self._garch_updates_since_fit >= self._config.garch_refit_interval:
            self._fit_garch()

    def _fit_garch(self) -> None:
        """Lazy-fit GARCH(1,1) on accumulated returns."""
        if len(self._return_history) < 50:
            return

        try:
            from sibyl.trading.garch_vol import GARCHVolPredictor

            if self._garch_predictor is None:
                self._garch_predictor = GARCHVolPredictor(min_observations=50)

            # roadmap: prefer rugarch's quasi-ML fit via the warm R worker when
            # available; get_rbridge() is None when R is absent → the scipy MLE
            # loop in GARCHVolPredictor.fit runs unchanged (fail-soft).
            from sibyl.ipc.r_bridge import get_rbridge

            self._garch_predictor.fit(np.array(self._return_history), rbridge=get_rbridge())  # type: ignore[attr-defined]
            self._garch_fitted = self._garch_predictor.is_fitted  # type: ignore[attr-defined]
            self._garch_updates_since_fit = 0
        except Exception:
            logger.debug("GARCH fit failed", exc_info=True)
            self._garch_fitted = False

    @property
    def vol_will_increase(self) -> bool:
        """GARCH forecast: True if next-period vol > current vol.

        Returns False when GARCH is not fitted or has too few observations.
        """
        if not self._garch_fitted or self._garch_predictor is None:
            return False
        try:
            return self._garch_predictor.predict_vol_increase()  # type: ignore[attr-defined,no-any-return]
        except Exception:
            return False

    # -- Vol targeting (Item 1.7) ------------------------------------------

    def vol_target_leverage(
        self,
        target_vol: float,
        max_leverage: float = 2.0,
    ) -> float:
        """Compute volatility-targeting leverage ratio.

        leverage = target_vol / realized_vol, capped at max_leverage.

        When realized vol is low, leverage > 1 (scale up exposure).
        When realized vol is high, leverage < 1 (scale down).

        Moreira & Muir (2017) — "Volatility-Managed Portfolios".

        Args:
            target_vol: Target annualized volatility (e.g. 0.10 = 10%).
            max_leverage: Maximum leverage multiplier.

        Returns:
            Leverage ratio in [0, max_leverage]. Returns 1.0 if vol
            estimate is unavailable.
        """
        vol = self.realized_vol
        if vol <= 0 or not self.is_active:
            return 1.0
        # Annualize the PnL vol (settlement-based, assume ~daily)
        annual_vol = vol * math.sqrt(252)
        if annual_vol <= 0:
            return 1.0
        leverage = target_vol / annual_vol
        return min(max(leverage, 0.0), max_leverage)
