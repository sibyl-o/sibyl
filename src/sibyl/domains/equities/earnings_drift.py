"""Post-Earnings Announcement Drift (PEAD) calculator.

Implements Standardized Unexpected Earnings (SUE) and Cumulative Abnormal
Return (CAR) scoring for detecting post-earnings drift signals.

Academic basis:
    Ball & Brown (1968) — original PEAD documentation.
    Bernard & Thomas (1989) — SUE-sorted portfolios show 60-day drift.
    Foster, Olsen & Shevlin (1984) — SUE standardization methodology.

Usage::

    calc = EarningsDriftCalculator()
    sue = calc.compute_sue(actual=1.50, consensus=1.00, historical_surprises=[0.1, -0.2, 0.3])
    car = calc.compute_car(prices_post=[100, 102, 104], benchmark_post=[100, 101, 101.5])
    signal = calc.score_drift(sue, car)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EarningsDriftConfig:
    """Configuration for PEAD calculator.

    Attributes:
        drift_windows: Trading-day windows for CAR measurement.
            Default (1, 5, 21, 63) captures overnight, 1-week, 1-month,
            and 1-quarter drift horizons.
        sue_lookback: Number of historical surprises for SUE standardization.
        sue_threshold: Absolute SUE above which surprise is considered significant.
    """

    drift_windows: tuple[int, ...] = (1, 5, 21, 63)
    sue_lookback: int = 8
    sue_threshold: float = 1.5


@dataclass
class EarningsSurprise:
    """Single earnings event with surprise score and drift metrics.

    Attributes:
        ticker: Stock ticker symbol.
        report_date: Earnings report date (ISO format string).
        actual_eps: Reported EPS.
        consensus_eps: Analyst consensus EPS estimate.
        sue_score: Standardized Unexpected Earnings.
        car: Cumulative abnormal returns per window, keyed by label
            (e.g. ``{"1d": 0.012, "5d": 0.034}``).
    """

    ticker: str
    report_date: str
    actual_eps: float
    consensus_eps: float
    sue_score: float
    car: dict[str, float] = field(default_factory=dict)


class EarningsDriftCalculator:
    """Compute PEAD signals from earnings surprises and price data.

    Parameters:
        config: Optional :class:`EarningsDriftConfig`. Uses defaults if *None*.
    """

    def __init__(self, config: EarningsDriftConfig | None = None) -> None:
        self.config = config or EarningsDriftConfig()

    # ------------------------------------------------------------------
    # SUE
    # ------------------------------------------------------------------

    def compute_sue(
        self,
        actual: float,
        consensus: float,
        historical_surprises: list[float] | np.ndarray,
    ) -> float:
        """Standardized Unexpected Earnings.

        SUE = (actual - consensus) / std(historical_surprises)

        Uses the most recent ``config.sue_lookback`` surprises for the
        standard deviation denominator.  If fewer than 2 historical
        observations are available or the standard deviation is zero, the
        raw difference ``actual - consensus`` is returned instead.

        Args:
            actual: Reported EPS.
            consensus: Analyst consensus EPS.
            historical_surprises: Past earnings surprise magnitudes
                (actual - consensus) used for standardization.

        Returns:
            SUE score (unbounded float).
        """
        raw_surprise = actual - consensus
        arr = np.asarray(historical_surprises, dtype=np.float64)

        # Trim to lookback window
        if len(arr) > self.config.sue_lookback:
            arr = arr[-self.config.sue_lookback :]

        if len(arr) < 2:
            logger.debug("Insufficient history (%d obs) — returning raw surprise", len(arr))
            return float(raw_surprise)

        std = float(np.std(arr, ddof=1))
        if std == 0.0:
            logger.debug("Zero std in historical surprises — returning raw surprise")
            return float(raw_surprise)

        return float(raw_surprise / std)

    # ------------------------------------------------------------------
    # CAR
    # ------------------------------------------------------------------

    def compute_car(
        self,
        prices_post: list[float] | np.ndarray,
        benchmark_post: list[float] | np.ndarray,
    ) -> dict[str, float]:
        """Cumulative Abnormal Returns for each configured drift window.

        CAR_w = (P_w / P_0 - 1) - (B_w / B_0 - 1)

        where *P* is the stock price series and *B* is the benchmark
        series, both starting from the announcement close.

        Args:
            prices_post: Stock prices starting from announcement close.
            benchmark_post: Benchmark prices starting from announcement close.

        Returns:
            Dict mapping window labels (e.g. ``"5d"``) to CAR values.
            Windows that exceed available data are omitted.
        """
        prices = np.asarray(prices_post, dtype=np.float64)
        bench = np.asarray(benchmark_post, dtype=np.float64)

        if len(prices) < 2 or len(bench) < 2:
            logger.debug(
                "Insufficient price data for CAR (%d prices, %d bench)",
                len(prices),
                len(bench),
            )
            return {}

        if prices[0] == 0.0 or bench[0] == 0.0:
            logger.warning("Zero base price — cannot compute CAR")
            return {}

        result: dict[str, float] = {}
        for window in self.config.drift_windows:
            if window >= len(prices) or window >= len(bench):
                continue
            stock_ret = prices[window] / prices[0] - 1.0
            bench_ret = bench[window] / bench[0] - 1.0
            result[f"{window}d"] = float(stock_ret - bench_ret)

        return result

    # ------------------------------------------------------------------
    # Composite signal
    # ------------------------------------------------------------------

    def score_drift(self, sue: float, car: dict[str, float]) -> float:
        """Composite PEAD signal combining SUE direction and CAR magnitude.

        signal = sign(SUE) * mean(CAR values)

        A positive signal indicates earnings beat + positive drift (or miss
        + negative drift reversal — the latter is unusual in practice).

        Args:
            sue: Standardized unexpected earnings score.
            car: CAR dict from :meth:`compute_car`.

        Returns:
            Composite drift signal.  Returns 0.0 if *car* is empty.
        """
        if not car:
            return 0.0
        mean_car = float(np.mean(list(car.values())))
        return float(np.sign(sue) * mean_car)

    # ------------------------------------------------------------------
    # Batch
    # ------------------------------------------------------------------

    def batch_score(
        self,
        earnings_data: list[dict],
        price_data: dict[str, list[float] | np.ndarray] | None = None,
        benchmark: list[float] | np.ndarray | None = None,
    ) -> list[EarningsSurprise]:
        """Process multiple earnings events.

        Each element of *earnings_data* is a dict with keys:

        - ``ticker`` (str)
        - ``report_date`` (str)
        - ``actual_eps`` (float)
        - ``consensus_eps`` (float)
        - ``historical_surprises`` (list[float])
        - ``prices_post`` (list[float])
        - ``benchmark_post`` (list[float])

        Per-event ``prices_post`` / ``benchmark_post`` override the
        top-level *price_data* / *benchmark* arguments when present.

        Args:
            earnings_data: List of earnings event dicts.
            price_data: Optional fallback ``{ticker: prices}`` mapping.
            benchmark: Optional fallback benchmark prices.

        Returns:
            List of :class:`EarningsSurprise` results.
        """
        results: list[EarningsSurprise] = []
        price_data = price_data or {}
        benchmark_arr = list(benchmark) if benchmark is not None else []

        for event in earnings_data:
            ticker = event.get("ticker", "UNKNOWN")
            report_date = event.get("report_date", "")
            actual = event.get("actual_eps", 0.0)
            consensus = event.get("consensus_eps", 0.0)
            hist = event.get("historical_surprises", [])

            sue = self.compute_sue(actual, consensus, hist)

            prices_post = event.get("prices_post", price_data.get(ticker, []))
            bench_post = event.get("benchmark_post", benchmark_arr)

            car = self.compute_car(prices_post, bench_post)

            results.append(
                EarningsSurprise(
                    ticker=ticker,
                    report_date=report_date,
                    actual_eps=actual,
                    consensus_eps=consensus,
                    sue_score=sue,
                    car=car,
                )
            )

        return results
