"""Idiosyncratic volatility puzzle signal calculator.

IVOL = annualized standard deviation of CAPM residuals. The idiosyncratic
volatility puzzle documents that high-IVOL stocks earn lower future returns
than low-IVOL stocks, contradicting the risk-return tradeoff.

Academic basis:
    Ang, Hodrick, Xing & Zhang (2006) — "The Cross-Section of Volatility and
    Expected Returns." Stocks with high idiosyncratic volatility relative to
    the Fama-French model have abysmally low average returns. One-month IVOL
    predicts next-month returns with a strongly negative coefficient.

    Ang, Hodrick, Xing & Zhang (2009) — "High Idiosyncratic Volatility and
    Low Returns: International and Further U.S. Evidence." Confirmed the
    puzzle internationally across 23 developed markets.

Usage::

    calc = IVOLCalculator()
    signal = calc.compute(stock_returns, market_returns)
    print(f"IVOL={signal.ivol:.4f}, beta={signal.capm_beta:.2f}, R2={signal.r_squared:.3f}")

    # Cross-section with ranking
    signals = calc.compute_cross_section({"AAPL": aapl_ret, "MSFT": msft_ret}, mkt_ret)
    for ticker, sig in signals.items():
        print(f"{ticker}: IVOL rank={sig.ivol_rank:.2f}")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IVOLConfig:
    """Configuration for idiosyncratic volatility computation.

    Attributes:
        lookback_days: Number of daily returns for the CAPM regression.
        min_observations: Minimum observations required; fewer yields NaN.
        annualization_factor: Trading days per year for scaling residual std.
        risk_free_rate: Daily risk-free rate (typically ~0 for short windows).
    """

    lookback_days: int = 252
    min_observations: int = 60
    annualization_factor: float = 252.0
    risk_free_rate: float = 0.0


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass
class IVOLSignal:
    """CAPM-based idiosyncratic volatility signal.

    Attributes:
        ivol: Annualized idiosyncratic volatility (residual std * sqrt(ann)).
        ivol_rank: Cross-sectional percentile rank in [0, 1].  NaN when
            computed in isolation (no cross-section).
        capm_alpha: OLS intercept (Jensen's alpha, daily).
        capm_beta: OLS slope (market beta).
        r_squared: Coefficient of determination of the CAPM regression.
        residual_std: Raw daily standard deviation of CAPM residuals.
        ivol_z: Z-score of current IVOL vs supplied historical IVOLs.
            Zero when no history is provided.
    """

    ivol: float
    ivol_rank: float
    capm_alpha: float
    capm_beta: float
    r_squared: float
    residual_std: float
    ivol_z: float


# ---------------------------------------------------------------------------
# Calculator
# ---------------------------------------------------------------------------


def _nan_signal() -> IVOLSignal:
    """Return an all-NaN signal for insufficient-data edge cases."""
    return IVOLSignal(
        ivol=float("nan"),
        ivol_rank=float("nan"),
        capm_alpha=float("nan"),
        capm_beta=float("nan"),
        r_squared=float("nan"),
        residual_std=float("nan"),
        ivol_z=float("nan"),
    )


class IVOLCalculator:
    """Compute idiosyncratic volatility from CAPM regression residuals.

    Runs OLS: ``stock_ret - rf = alpha + beta * (mkt_ret - rf) + epsilon``.
    IVOL is defined as ``std(epsilon) * sqrt(annualization_factor)``.

    Pure numpy implementation — no sklearn dependency.
    """

    def __init__(self, config: IVOLConfig | None = None) -> None:
        self._cfg = config or IVOLConfig()

    # -- public API ---------------------------------------------------------

    def compute(
        self,
        stock_returns: np.ndarray,
        market_returns: np.ndarray,
    ) -> IVOLSignal:
        """Compute IVOL for a single stock.

        Args:
            stock_returns: 1-D array of daily stock returns.
            market_returns: 1-D array of daily market returns (same length).

        Returns:
            :class:`IVOLSignal` with ``ivol_rank=NaN`` (no cross-section)
            and ``ivol_z=0.0`` (no history).
        """
        stock_ret = np.asarray(stock_returns, dtype=np.float64)
        mkt_ret = np.asarray(market_returns, dtype=np.float64)

        if stock_ret.shape != mkt_ret.shape:
            logger.warning(
                "Mismatched array lengths: stock=%d, market=%d",
                len(stock_ret),
                len(mkt_ret),
            )
            return _nan_signal()

        # Use trailing lookback window
        n = min(len(stock_ret), self._cfg.lookback_days)
        stock_ret = stock_ret[-n:]
        mkt_ret = mkt_ret[-n:]

        if n < self._cfg.min_observations:
            logger.debug(
                "Too few observations for IVOL: need %d, got %d",
                self._cfg.min_observations,
                n,
            )
            return _nan_signal()

        # Excess returns
        y = stock_ret - self._cfg.risk_free_rate
        x = mkt_ret - self._cfg.risk_free_rate

        alpha, beta, residuals, r_squared = self._ols_regression(y, x)

        residual_std = float(np.std(residuals, ddof=1))
        ivol = residual_std * np.sqrt(self._cfg.annualization_factor)

        return IVOLSignal(
            ivol=ivol,
            ivol_rank=float("nan"),
            capm_alpha=alpha,
            capm_beta=beta,
            r_squared=r_squared,
            residual_std=residual_std,
            ivol_z=0.0,
        )

    def compute_cross_section(
        self,
        returns_dict: dict[str, np.ndarray],
        market_returns: np.ndarray,
    ) -> dict[str, IVOLSignal]:
        """Compute IVOL for multiple stocks and rank them.

        Args:
            returns_dict: Mapping of ticker -> daily returns array.
            market_returns: 1-D array of daily market returns.

        Returns:
            Dict of ticker -> :class:`IVOLSignal` with ``ivol_rank`` populated.
        """
        signals: dict[str, IVOLSignal] = {}
        for ticker, stock_ret in returns_dict.items():
            signals[ticker] = self.compute(stock_ret, market_returns)

        # Rank by IVOL (ascending: low IVOL = low rank = 0)
        valid = {
            t: s.ivol for t, s in signals.items() if np.isfinite(s.ivol)
        }
        if len(valid) <= 1:
            # Single stock or all NaN — set rank to 0.5 for valid, NaN for invalid
            for ticker, sig in signals.items():
                if np.isfinite(sig.ivol):
                    sig.ivol_rank = 0.5
            return signals

        sorted_tickers = sorted(valid.keys(), key=lambda t: valid[t])
        n = len(sorted_tickers)
        for i, ticker in enumerate(sorted_tickers):
            signals[ticker].ivol_rank = i / (n - 1)

        return signals

    def extract_features(
        self,
        stock_returns: np.ndarray,
        market_returns: np.ndarray,
        historical_ivols: np.ndarray | None = None,
    ) -> dict[str, float]:
        """Extract a flat feature dictionary for downstream ML models.

        Args:
            stock_returns: 1-D array of daily stock returns.
            market_returns: 1-D array of daily market returns.
            historical_ivols: Optional array of past IVOL values for z-scoring.

        Returns:
            Dict with keys: ``ivol``, ``ivol_rank``, ``capm_alpha``,
            ``capm_beta``, ``r_squared``, ``residual_std``, ``ivol_z``.
        """
        signal = self.compute(stock_returns, market_returns)

        # Z-score against historical IVOLs
        if historical_ivols is not None and np.isfinite(signal.ivol):
            hist = np.asarray(historical_ivols, dtype=np.float64)
            hist = hist[np.isfinite(hist)]
            if len(hist) >= 2:
                std = float(np.std(hist, ddof=1))
                if std > 1e-12:
                    signal.ivol_z = (signal.ivol - float(np.mean(hist))) / std

        return {
            "ivol": signal.ivol,
            "ivol_rank": signal.ivol_rank,
            "capm_alpha": signal.capm_alpha,
            "capm_beta": signal.capm_beta,
            "r_squared": signal.r_squared,
            "residual_std": signal.residual_std,
            "ivol_z": signal.ivol_z,
        }

    # -- internal -----------------------------------------------------------

    def _ols_regression(
        self,
        y: np.ndarray,
        x: np.ndarray,
    ) -> tuple[float, float, np.ndarray, float]:
        """Pure-numpy OLS: y = alpha + beta * x + epsilon.

        Args:
            y: Dependent variable (excess stock returns).
            x: Independent variable (excess market returns).

        Returns:
            (alpha, beta, residuals, r_squared).
        """
        x_mean = float(np.mean(x))
        y_mean = float(np.mean(y))

        x_dev = x - x_mean
        var_x = float(np.dot(x_dev, x_dev))

        if var_x < 1e-15:
            # Constant market returns — no regression possible
            logger.debug("Market returns are constant; beta=0, alpha=mean(y)")
            residuals = y - y_mean
            ss_res = float(np.dot(residuals, residuals))
            ss_tot = ss_res  # since beta=0
            r_squared = 0.0
            return y_mean, 0.0, residuals, r_squared

        beta = float(np.dot(x_dev, y - y_mean)) / var_x
        alpha = y_mean - beta * x_mean

        residuals = y - (alpha + beta * x)

        ss_res = float(np.dot(residuals, residuals))
        y_dev = y - y_mean
        ss_tot = float(np.dot(y_dev, y_dev))

        if ss_tot < 1e-15:
            r_squared = 0.0
        else:
            r_squared = max(0.0, 1.0 - ss_res / ss_tot)

        return alpha, beta, residuals, r_squared
