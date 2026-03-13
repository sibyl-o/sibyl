"""Factor timing signal model for style rotation.

Predicts which style factors (value, momentum, quality, size, low_vol) will
outperform based on macro conditions and factor valuations.  Combines three
signal sources -- factor momentum, factor valuation spreads, and macro regime
-- into a composite timing score per factor.

Academic basis:
    Asness, Ilmanen, Israel, Moskowitz (2015) -- Fact, Fiction and Value Investing.
    Arnott, Beck, Kalesnik (2016) -- Timing "Smart Beta" Strategies?
    Bender, Sun, Thomas (2019) -- 100 Years of Factor Timing.

Usage::

    model = FactorTimingModel()
    signal = model.compute_signals(
        factor_returns={
            "value": pd.Series(...),
            "momentum": pd.Series(...),
            ...
        },
        macro_features={"vix": 22.0, "yield_curve_slope": -0.5, "credit_spread": 4.2},
    )
    tilts = signal.recommended_tilts  # {"value": 0.35, "momentum": -0.15, ...}
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_EPSILON = 1e-8

# Macro feature keys used for regime classification.
_VIX_KEY = "vix"
_SLOPE_KEY = "yield_curve_slope"
_CREDIT_KEY = "credit_spread"

# Regime-conditional macro tilts: factor biases per macro regime.
# Positive = overweight, negative = underweight.
_REGIME_TILTS: dict[str, dict[str, float]] = {
    "risk_on": {
        "value": 0.3,
        "momentum": 0.4,
        "quality": -0.1,
        "size": 0.3,
        "low_vol": -0.3,
    },
    "risk_off": {
        "value": -0.2,
        "momentum": -0.3,
        "quality": 0.4,
        "size": -0.3,
        "low_vol": 0.5,
    },
    "neutral": {
        "value": 0.0,
        "momentum": 0.0,
        "quality": 0.0,
        "size": 0.0,
        "low_vol": 0.0,
    },
}

VALID_REGIMES = frozenset({"risk_on", "risk_off", "neutral"})


@dataclass(frozen=True)
class FactorTimingConfig:
    """Configuration for factor timing signals.

    Attributes:
        factors: Style factors to time.
        lookback: Maximum history length (trading days) used for valuation z-scores.
        signal_windows: Windows (trading days) for multi-horizon momentum.
        z_score_lookback: History length for valuation spread z-score.
    """

    factors: tuple[str, ...] = ("value", "momentum", "quality", "size", "low_vol")
    lookback: int = 252
    signal_windows: tuple[int, ...] = (21, 63, 126)
    z_score_lookback: int = 504


@dataclass
class FactorTimingSignal:
    """Result container for factor timing signals.

    Attributes:
        factor_scores: Composite timing score per factor.
        recommended_tilts: Normalized tilts (absolute values sum to 1).
        regime: Macro regime label ("risk_on", "risk_off", "neutral").
        factor_momentum: Recent factor returns per window (averaged).
        factor_valuation: Factor valuation spread z-score.
    """

    factor_scores: dict[str, float] = field(default_factory=dict)
    recommended_tilts: dict[str, float] = field(default_factory=dict)
    regime: str = "neutral"
    factor_momentum: dict[str, float] = field(default_factory=dict)
    factor_valuation: dict[str, float] = field(default_factory=dict)


class FactorTimingModel:
    """Compute factor timing signals from factor returns and macro features.

    Combines three signal sources into a composite per-factor score:

    1. **Factor momentum** -- multi-window weighted average of recent returns.
    2. **Factor valuation** -- z-score of a factor's valuation spread vs history.
    3. **Macro regime** -- threshold-based classification → regime-conditional tilts.

    The composite score is an equal-weighted average of the three signals.
    Recommended tilts normalize the scores so their absolute values sum to 1.
    """

    def __init__(self, config: FactorTimingConfig | None = None) -> None:
        self._config = config or FactorTimingConfig()

    @property
    def config(self) -> FactorTimingConfig:
        return self._config

    # -- public API --------------------------------------------------------

    def compute_signals(
        self,
        factor_returns: dict[str, pd.Series],
        macro_features: dict[str, float],
    ) -> FactorTimingSignal:
        """Compute timing signals for all configured factors.

        Args:
            factor_returns: Mapping of factor name to time series of returns.
            macro_features: Mapping of macro indicator names to current values
                (expects at least ``vix``, ``yield_curve_slope``,
                ``credit_spread``).

        Returns:
            :class:`FactorTimingSignal` with scores, tilts, and regime.
        """
        regime = self._classify_regime(macro_features)
        regime_tilts = _REGIME_TILTS.get(regime, _REGIME_TILTS["neutral"])

        factor_scores: dict[str, float] = {}
        factor_momentum: dict[str, float] = {}
        factor_valuation: dict[str, float] = {}

        for factor in self._config.factors:
            returns = factor_returns.get(factor)

            # Momentum signal
            if returns is not None and len(returns) > 0:
                mom = self.factor_momentum_signal(returns, self._config.signal_windows)
            else:
                mom = 0.0
            factor_momentum[factor] = mom

            # Valuation signal (use returns as proxy for spread time series)
            if returns is not None and len(returns) > 0:
                val = self.factor_valuation_signal(returns)
            else:
                val = 0.0
            factor_valuation[factor] = val

            # Macro signal from regime tilts
            macro_sig = regime_tilts.get(factor, 0.0)

            # Combine into composite score
            factor_scores[factor] = self.combine_signals(mom, val, macro_sig)

        # Normalize into recommended tilts
        recommended_tilts = self._normalize_tilts(factor_scores)

        return FactorTimingSignal(
            factor_scores=factor_scores,
            recommended_tilts=recommended_tilts,
            regime=regime,
            factor_momentum=factor_momentum,
            factor_valuation=factor_valuation,
        )

    # -- signal components -------------------------------------------------

    def factor_momentum_signal(
        self,
        returns: pd.Series,
        windows: tuple[int, ...] | None = None,
    ) -> float:
        """Multi-window momentum signal (weighted average of cumulative returns).

        Computes cumulative return over each window and averages them.  Windows
        longer than the available history are skipped.

        Args:
            returns: Time series of factor returns.
            windows: Lookback windows in trading days.  Defaults to config.

        Returns:
            Average cumulative return across valid windows, or 0.0 if none
            are computable.
        """
        if windows is None:
            windows = self._config.signal_windows

        arr = np.asarray(returns, dtype=float)
        arr = arr[np.isfinite(arr)]
        if len(arr) == 0:
            return 0.0

        signals: list[float] = []
        for w in windows:
            if w > len(arr):
                continue
            cum_ret = float(np.sum(arr[-w:]))
            signals.append(cum_ret)

        if not signals:
            # Fall back to total return if all windows exceed history length
            return float(np.sum(arr))

        return float(np.mean(signals))

    def factor_valuation_signal(self, spread_ts: pd.Series) -> float:
        """Z-score of the current factor spread relative to its own history.

        Args:
            spread_ts: Time series of the factor's valuation spread (or
                returns as a proxy).

        Returns:
            Z-score (positive = expensive/stretched, negative = cheap).
            Returns 0.0 if insufficient history.
        """
        arr = np.asarray(spread_ts, dtype=float)
        arr = arr[np.isfinite(arr)]
        lookback = self._config.z_score_lookback
        if len(arr) < 2:
            return 0.0

        history = arr[-lookback:] if len(arr) >= lookback else arr
        current = float(arr[-1])

        mu = float(np.mean(history))
        sigma = float(np.std(history, ddof=1))
        if sigma < _EPSILON:
            return 0.0

        return (current - mu) / sigma

    def combine_signals(
        self,
        momentum: float,
        valuation: float,
        macro: float,
    ) -> float:
        """Equal-weighted average of the three signal components.

        Args:
            momentum: Factor momentum signal.
            valuation: Factor valuation z-score signal.
            macro: Macro regime tilt for this factor.

        Returns:
            Composite timing score.
        """
        return (momentum + valuation + macro) / 3.0

    # -- regime classification ---------------------------------------------

    def _classify_regime(self, macro_features: dict[str, float]) -> str:
        """Simple threshold regime classification from macro features.

        Rules:
            - **risk_off**: VIX > 25 *or* yield curve slope < -0.5
            - **risk_on**: VIX < 15 *and* credit spread < 4.0
            - **neutral**: otherwise

        NaN macro values are treated as neutral (ignored).
        """
        vix = macro_features.get(_VIX_KEY)
        slope = macro_features.get(_SLOPE_KEY)
        credit = macro_features.get(_CREDIT_KEY)

        # Treat NaN as absent
        if vix is not None and np.isnan(vix):
            vix = None
        if slope is not None and np.isnan(slope):
            slope = None
        if credit is not None and np.isnan(credit):
            credit = None

        # Risk-off triggers
        if vix is not None and vix > 25.0:
            return "risk_off"
        if slope is not None and slope < -0.5:
            return "risk_off"

        # Risk-on triggers (require both conditions)
        if vix is not None and credit is not None:
            if vix < 15.0 and credit < 4.0:
                return "risk_on"

        return "neutral"

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _normalize_tilts(scores: dict[str, float]) -> dict[str, float]:
        """Normalize factor scores so absolute values sum to 1.0.

        If all scores are zero, returns equal-magnitude tilts (1/N each,
        all positive).
        """
        total = sum(abs(v) for v in scores.values())
        if total < _EPSILON:
            n = len(scores)
            if n == 0:
                return {}
            equal = 1.0 / n
            return {k: equal for k in scores}
        return {k: v / total for k, v in scores.items()}
