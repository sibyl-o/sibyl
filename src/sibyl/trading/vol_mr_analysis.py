"""Volatility mean-reversion analysis with drawdown filtering.

Documents the **negative research result** that volatility mean-reversion
signals do not survive drawdown filters.  When a portfolio is in drawdown
(peak-to-trough exceeding a threshold), the volatility MR signals that
fire during those periods produce significantly worse risk-adjusted
returns than the unfiltered signal set.

The mechanism is intuitive: vol mean-reversion bets that the current high
(or low) volatility will revert to its long-run mean.  But during
drawdowns, elevated vol is *informative* — it reflects genuine regime
stress rather than transient noise.  Filtering those signals removes the
very periods where the strategy appeared profitable in backtests,
revealing that most of the raw signal's edge was illusory
(drawdown-coincident vol spikes that happened to precede recoveries).

References
----------
- Cont, R. (2001). "Empirical properties of asset returns: stylized
  facts and statistical issues." *Quantitative Finance* 1(2):223-236.
- Bollerslev, T. (1986). "Generalized Autoregressive Conditional
  Heteroskedasticity." *Journal of Econometrics* 31(3):307-327.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class VolMRConfig:
    """Configuration for :class:`VolMRAnalyzer`."""

    lookback_window: int = 21
    mr_threshold: float = 1.5
    drawdown_filter_pct: float = 10.0
    vol_halflife: int = 10
    annualization: float = 252.0


@dataclass
class VolMRResult:
    """Output of :meth:`VolMRAnalyzer.analyze`.

    The key finding is ``sharpe_degradation``: the drop in Sharpe ratio
    once drawdown-period signals are removed.  A large positive value
    confirms that the raw signal's edge was concentrated in drawdown
    periods and therefore unreliable.
    """

    raw_sharpe: float
    filtered_sharpe: float
    sharpe_degradation: float
    n_signals_raw: int
    n_signals_filtered: int
    filter_rejection_rate: float
    is_negative_result: bool = True
    avg_raw_return: float = 0.0
    avg_filtered_return: float = 0.0


class VolMRAnalyzer:
    """Analyze volatility mean-reversion signal fragility under drawdown filters.

    This analyzer demonstrates that vol MR strategies look attractive in
    raw backtests but degrade sharply once periods of significant drawdown
    are excluded — a classic example of a strategy whose apparent edge is
    an artefact of survivorship in stressed regimes.

    Parameters
    ----------
    config : VolMRConfig | None
        Tunables.  ``None`` uses sensible defaults.
    """

    def __init__(self, config: VolMRConfig | None = None) -> None:
        self._config = config or VolMRConfig()

    # -- Public interface ---------------------------------------------------

    def analyze(
        self,
        returns: np.ndarray,
        vol_series: np.ndarray | None = None,
    ) -> VolMRResult:
        """Run the full vol MR fragility analysis.

        Parameters
        ----------
        returns : np.ndarray
            Daily (or period) returns series.
        vol_series : np.ndarray | None
            Pre-computed volatility series.  If ``None``, EWMA vol is
            estimated from *returns* via :meth:`compute_vol`.

        Returns
        -------
        VolMRResult
            Comparison of raw vs drawdown-filtered signal performance.
        """
        returns = np.asarray(returns, dtype=np.float64)

        if len(returns) < self._config.lookback_window + 1:
            logger.warning(
                "vol_mr_short_series",
                n=len(returns),
                required=self._config.lookback_window + 1,
            )
            return VolMRResult(
                raw_sharpe=0.0,
                filtered_sharpe=0.0,
                sharpe_degradation=0.0,
                n_signals_raw=0,
                n_signals_filtered=0,
                filter_rejection_rate=0.0,
                avg_raw_return=0.0,
                avg_filtered_return=0.0,
            )

        if vol_series is None:
            vol_series = self.compute_vol(returns)
        else:
            vol_series = np.asarray(vol_series, dtype=np.float64)

        raw_signals = self.generate_mr_signals(vol_series)
        filtered_signals = self.apply_drawdown_filter(raw_signals, returns)

        raw_sharpe = self._compute_sharpe(returns, raw_signals)
        filtered_sharpe = self._compute_sharpe(returns, filtered_signals)

        n_raw = int(np.sum(raw_signals != 0))
        n_filtered = int(np.sum(filtered_signals != 0))
        rejection_rate = 1.0 - (n_filtered / n_raw) if n_raw > 0 else 0.0

        raw_weighted = returns * raw_signals
        filt_weighted = returns * filtered_signals
        avg_raw = float(np.mean(raw_weighted[raw_signals != 0])) if n_raw > 0 else 0.0
        avg_filt = (
            float(np.mean(filt_weighted[filtered_signals != 0]))
            if n_filtered > 0
            else 0.0
        )

        degradation = raw_sharpe - filtered_sharpe

        logger.info(
            "vol_mr_analysis_complete",
            raw_sharpe=round(raw_sharpe, 4),
            filtered_sharpe=round(filtered_sharpe, 4),
            degradation=round(degradation, 4),
            rejection_rate=round(rejection_rate, 4),
        )

        return VolMRResult(
            raw_sharpe=raw_sharpe,
            filtered_sharpe=filtered_sharpe,
            sharpe_degradation=degradation,
            n_signals_raw=n_raw,
            n_signals_filtered=n_filtered,
            filter_rejection_rate=rejection_rate,
            is_negative_result=filtered_sharpe < raw_sharpe,
            avg_raw_return=avg_raw,
            avg_filtered_return=avg_filt,
        )

    def compute_vol(self, returns: np.ndarray) -> np.ndarray:
        """EWMA volatility estimation.

        Uses exponentially weighted moving variance with the configured
        halflife, then takes the square root and annualises.

        Parameters
        ----------
        returns : np.ndarray
            Daily (or period) returns.

        Returns
        -------
        np.ndarray
            Annualised EWMA volatility, same length as *returns*.
        """
        returns = np.asarray(returns, dtype=np.float64)
        n = len(returns)
        if n == 0:
            return np.array([], dtype=np.float64)

        alpha = 1.0 - np.exp(-np.log(2.0) / self._config.vol_halflife)
        vol = np.zeros(n, dtype=np.float64)
        variance = returns[0] ** 2

        for i in range(n):
            variance = alpha * returns[i] ** 2 + (1.0 - alpha) * variance
            vol[i] = np.sqrt(variance) * np.sqrt(self._config.annualization)

        return vol

    def generate_mr_signals(self, vol_series: np.ndarray) -> np.ndarray:
        """Generate mean-reversion signals from a volatility series.

        Computes a rolling z-score of volatility relative to its rolling
        mean and standard deviation.  A signal of 1 fires when the
        z-score exceeds ``mr_threshold`` (vol is unusually high — bet on
        reversion downward).

        Parameters
        ----------
        vol_series : np.ndarray
            Volatility series (e.g. from :meth:`compute_vol`).

        Returns
        -------
        np.ndarray
            Binary signal array (0 or 1), same length as *vol_series*.
        """
        vol_series = np.asarray(vol_series, dtype=np.float64)
        n = len(vol_series)
        signals = np.zeros(n, dtype=np.float64)
        window = self._config.lookback_window

        for i in range(window, n):
            lookback = vol_series[i - window : i]
            mu = np.mean(lookback)
            sigma = np.std(lookback, ddof=1)
            if sigma > 1e-12:
                z = (vol_series[i] - mu) / sigma
                if z > self._config.mr_threshold:
                    signals[i] = 1.0

        return signals

    def apply_drawdown_filter(
        self,
        signals: np.ndarray,
        returns: np.ndarray,
    ) -> np.ndarray:
        """Zero out signals that occur during significant drawdown periods.

        Parameters
        ----------
        signals : np.ndarray
            Raw signal array (from :meth:`generate_mr_signals`).
        returns : np.ndarray
            Returns series used to compute running drawdown.

        Returns
        -------
        np.ndarray
            Copy of *signals* with entries zeroed where drawdown exceeds
            ``drawdown_filter_pct``.
        """
        signals = np.asarray(signals, dtype=np.float64)
        returns = np.asarray(returns, dtype=np.float64)
        dd = self._compute_drawdown_series(returns)
        threshold = self._config.drawdown_filter_pct / 100.0

        filtered = signals.copy()
        filtered[dd > threshold] = 0.0
        return filtered

    # -- Private helpers ----------------------------------------------------

    def _compute_sharpe(
        self,
        returns: np.ndarray,
        signals: np.ndarray,
    ) -> float:
        """Annualised Sharpe ratio of signal-weighted returns.

        Parameters
        ----------
        returns : np.ndarray
            Raw returns.
        signals : np.ndarray
            Position signals (0 or 1).

        Returns
        -------
        float
            Annualised Sharpe.  Returns 0.0 when there are no active
            signals or when standard deviation is zero.
        """
        weighted = returns * signals
        active = weighted[signals != 0]

        if len(active) == 0:
            return 0.0

        mu = float(np.mean(active))
        sigma = float(np.std(active, ddof=1)) if len(active) > 1 else 0.0

        if sigma < 1e-12:
            return 0.0

        return (mu / sigma) * np.sqrt(self._config.annualization)

    def _compute_drawdown_series(self, returns: np.ndarray) -> np.ndarray:
        """Running drawdown (fractional) from equity peak.

        Parameters
        ----------
        returns : np.ndarray
            Period returns.

        Returns
        -------
        np.ndarray
            Drawdown series in [0, 1], same length as *returns*.
            A value of 0.10 means 10% below the running peak.
        """
        n = len(returns)
        if n == 0:
            return np.array([], dtype=np.float64)

        equity = np.cumprod(1.0 + returns)
        peak = np.maximum.accumulate(equity)
        dd = (peak - equity) / np.where(peak > 0, peak, 1.0)
        return dd
