"""IV skew signal analyzer for equities options-derived alpha.

Extracts directional signals from the shape of the options IV surface:
- Put-call skew (25-delta and 10-delta)
- Term structure slope (contango/backwardation)
- Butterfly spread (wing vs ATM richness)
- Risk reversal (call-put asymmetry)
- Composite z-scored signal

Academic basis:
    Bollen & Whaley (2004) — "Does Net Buying Pressure Affect the Shape
    of Implied Volatility Functions?" Demonstrated that demand-driven skew
    changes predict underlying returns.

    Xing, Zhang & Zhao (2010) — "What Does the Individual Option Volatility
    Smirk Tell Us About Future Equity Returns?" Put-call skew as predictor.

Usage::

    analyzer = IVSkewAnalyzer()
    signal = analyzer.compute(
        iv_surface={"put_25d": 0.28, "call_25d": 0.22, "atm": 0.24,
                     "put_10d": 0.35, "call_10d": 0.20,
                     "30d": 0.24, "60d": 0.26, "90d": 0.27},
        history=historical_skew_df,
    )
    print(f"Skew z={signal.skew_zscore:.2f}, composite={signal.composite_signal:.3f}")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IVSkewConfig:
    """Configuration for IV skew signal extraction.

    Attributes:
        delta_puts: Put delta levels to read from the surface.
        delta_calls: Call delta levels to read from the surface.
        term_tenors: Tenor buckets in days for term structure analysis.
        z_score_lookback: Number of observations for z-score history.
        composite_weights: Weights for (skew, term_slope, butterfly,
            risk_reversal) in the composite signal.
    """

    delta_puts: tuple[float, ...] = (0.25, 0.10)
    delta_calls: tuple[float, ...] = (0.25, 0.10)
    term_tenors: tuple[int, ...] = (30, 60, 90)
    z_score_lookback: int = 63
    composite_weights: tuple[float, ...] = (0.35, 0.20, 0.20, 0.25)


# ---------------------------------------------------------------------------
# Signal dataclass
# ---------------------------------------------------------------------------


@dataclass
class IVSkewSignal:
    """Extracted IV skew signal.

    Attributes:
        put_call_skew: 25D put IV - 25D call IV.
            Positive = more bearish sentiment (puts are richer).
        skew_zscore: Z-score of current skew vs rolling history.
            Zero when no history is provided.
        term_slope: Longest tenor IV - shortest tenor IV.
            Positive = contango (normal), negative = backwardation (fear).
        butterfly: Average wing IV - ATM IV.
            Positive = fat tails priced in (kurtosis premium).
        risk_reversal: Call 25D IV - Put 25D IV.
            Positive = bullish skew (calls richer than puts).
        composite_signal: Weighted combination of normalised components.
    """

    put_call_skew: float
    skew_zscore: float
    term_slope: float
    butterfly: float
    risk_reversal: float
    composite_signal: float


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------


class IVSkewAnalyzer:
    """Compute directional signals from option IV surface shape.

    Accepts a flat dictionary of IV readings keyed by standard labels
    (``put_25d``, ``call_25d``, ``atm``, ``30d``, ``60d``, ``90d``, etc.)
    and returns an :class:`IVSkewSignal` with all sub-components plus a
    weighted composite.

    Optionally accepts a :class:`~pandas.DataFrame` of historical skew
    values for z-scoring.
    """

    def __init__(self, config: IVSkewConfig | None = None) -> None:
        self._cfg = config or IVSkewConfig()

    # -- public API ---------------------------------------------------------

    def compute(
        self,
        iv_surface: dict[str, float],
        history: pd.DataFrame | None = None,
    ) -> IVSkewSignal:
        """Compute all IV skew signals from an IV surface snapshot.

        Args:
            iv_surface: Dict with keys like ``"put_25d"``, ``"call_25d"``,
                ``"atm"``, ``"put_10d"``, ``"call_10d"``, ``"30d"``,
                ``"60d"``, ``"90d"``.  Missing keys produce ``NaN`` for
                the affected sub-signal.
            history: Optional DataFrame with a ``"put_call_skew"`` column
                (most recent last) for z-score computation.

        Returns:
            Populated :class:`IVSkewSignal`.
        """
        put_25d = _get(iv_surface, "put_25d")
        call_25d = _get(iv_surface, "call_25d")
        atm = _get(iv_surface, "atm")

        # Primary signals
        skew = self.put_call_skew(put_25d, call_25d)
        rr = self.risk_reversal(call_25d, put_25d)

        # Term structure
        ivs_by_tenor = {
            t: _get(iv_surface, f"{t}d")
            for t in self._cfg.term_tenors
        }
        ts = self.term_structure_slope(ivs_by_tenor)

        # Butterfly: average of 25D wings minus ATM
        wing_avg = _wing_average(put_25d, call_25d)
        bf = self.butterfly_spread(wing_avg, atm)

        # Z-score of skew
        skew_z = 0.0
        if history is not None and "put_call_skew" in history.columns:
            hist_vals = (
                history["put_call_skew"]
                .dropna()
                .values[-self._cfg.z_score_lookback :]
            )
            if len(hist_vals) >= 2 and np.isfinite(skew):
                skew_z = self.z_score(skew, hist_vals)

        # Composite
        composite = self._composite(skew, ts, bf, rr, skew_z)

        return IVSkewSignal(
            put_call_skew=skew,
            skew_zscore=skew_z,
            term_slope=ts,
            butterfly=bf,
            risk_reversal=rr,
            composite_signal=composite,
        )

    # -- sub-signal methods -------------------------------------------------

    @staticmethod
    def put_call_skew(put_iv: float, call_iv: float) -> float:
        """25D put IV minus 25D call IV.

        Positive when puts are relatively expensive (bearish demand).
        """
        if np.isnan(put_iv) or np.isnan(call_iv):
            return float("nan")
        return put_iv - call_iv

    @staticmethod
    def term_structure_slope(ivs_by_tenor: dict[int, float]) -> float:
        """Longest-tenor IV minus shortest-tenor IV.

        Positive = contango (normal upward term structure).
        Negative = backwardation (fear / event-driven).
        """
        valid = {
            t: v for t, v in ivs_by_tenor.items() if np.isfinite(v)
        }
        if len(valid) < 2:
            return float("nan")
        sorted_tenors = sorted(valid.keys())
        return valid[sorted_tenors[-1]] - valid[sorted_tenors[0]]

    @staticmethod
    def butterfly_spread(wing_avg: float, atm_iv: float) -> float:
        """Average wing IV minus ATM IV.

        Positive = fat tails priced in (kurtosis premium).
        """
        if np.isnan(wing_avg) or np.isnan(atm_iv):
            return float("nan")
        return wing_avg - atm_iv

    @staticmethod
    def risk_reversal(call_iv: float, put_iv: float) -> float:
        """Call 25D IV minus Put 25D IV.

        Positive = bullish skew (calls richer). Opposite sign to
        :meth:`put_call_skew` by construction.
        """
        if np.isnan(call_iv) or np.isnan(put_iv):
            return float("nan")
        return call_iv - put_iv

    @staticmethod
    def z_score(value: float, history: np.ndarray) -> float:
        """Standard z-score with safe division.

        Returns 0.0 when std is zero or fewer than 2 observations.
        """
        if len(history) < 2:
            return 0.0
        arr = np.asarray(history, dtype=np.float64)
        std = float(np.nanstd(arr, ddof=1))
        if std < 1e-12:
            return 0.0
        mean = float(np.nanmean(arr))
        return (value - mean) / std

    # -- private helpers ----------------------------------------------------

    def _composite(
        self,
        skew: float,
        term_slope: float,
        butterfly: float,
        risk_reversal: float,
        skew_z: float,
    ) -> float:
        """Weighted composite of normalised sub-signals.

        When z-scored history is available, uses the z-scored skew;
        otherwise uses the raw skew.  Non-finite components are excluded
        and weights renormalised.
        """
        # Use z-scored skew when available, else raw skew
        skew_component = skew_z if skew_z != 0.0 else skew

        raw = [skew_component, term_slope, butterfly, risk_reversal]
        weights = list(self._cfg.composite_weights)

        # Drop non-finite and renormalise
        finite_vals: list[float] = []
        finite_weights: list[float] = []
        for v, w in zip(raw, weights):
            if np.isfinite(v):
                finite_vals.append(v)
                finite_weights.append(w)

        if not finite_vals:
            return float("nan")

        total_w = sum(finite_weights)
        if total_w < 1e-12:
            return 0.0

        return sum(v * w / total_w for v, w in zip(finite_vals, finite_weights))


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _get(surface: dict[str, float], key: str) -> float:
    """Safely retrieve a float from the IV surface dict."""
    if not surface:
        return float("nan")
    val = surface.get(key)
    if val is None:
        return float("nan")
    try:
        return float(val)
    except (TypeError, ValueError):
        return float("nan")


def _wing_average(put_iv: float, call_iv: float) -> float:
    """Average of two wing IVs, handling NaN gracefully."""
    if np.isnan(put_iv) and np.isnan(call_iv):
        return float("nan")
    if np.isnan(put_iv):
        return call_iv
    if np.isnan(call_iv):
        return put_iv
    return (put_iv + call_iv) / 2.0
