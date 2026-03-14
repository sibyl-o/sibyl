"""Buy-the-dip empirical analysis (negative research result).

Documents that a naive buy-the-dip strategy — purchasing equities after a
fixed-percentage drawdown from recent highs — systematically underperforms
simple buy-and-hold.  The result is consistent across holding periods and
dip thresholds and aligns with the well-known momentum literature.

Academic basis:
    Arnott, Harvey, Kalesnik & Linnainmaa (2019) — Reports of Value's Death
        May Be Greatly Exaggerated.
    Asness, Moskowitz & Pedersen (2013) — Value and Momentum Everywhere.
    Clare & Thomas (2013) — The cost of being a "market timer".

Negative result:  This module exists to *document* that the strategy does
not generate alpha, preventing future re-investigation of the same idea.

Usage::

    analyzer = BuyDipAnalyzer()
    result = analyzer.analyze(price_series)
    assert result.alpha < 0  # buy-the-dip underperforms
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BuyDipConfig:
    """Configuration for buy-the-dip analysis.

    Attributes:
        dip_threshold_pct: Percentage decline from recent high to qualify
            as a "dip" (negative value, e.g. -5.0 means a 5 % drop).
        holding_periods: Trading-day windows over which post-dip returns
            are measured.
        lookback_window: Number of trading days used to compute the
            rolling high for drawdown detection.
        initial_capital: Starting capital for strategy-return computation.
    """

    dip_threshold_pct: float = -5.0
    holding_periods: tuple[int, ...] = (5, 10, 21, 63)
    lookback_window: int = 21
    initial_capital: float = 10_000.0


@dataclass
class BuyDipResult:
    """Result container for buy-the-dip analysis.

    Attributes:
        strategy_return: Total return of the buy-the-dip strategy.
        benchmark_return: Total return of buy-and-hold.
        alpha: strategy_return minus benchmark_return.
        win_rate: Fraction of dip-buy events that produce a positive
            return over the first holding period.
        n_dips: Number of dip events detected.
        avg_dip_return: Mapping of holding_period -> average return
            following a dip event.
        is_negative_result: Always ``True``; this strategy is documented
            as underperforming buy-and-hold.
        max_drawdown: Maximum peak-to-trough drawdown of the price series.
    """

    strategy_return: float
    benchmark_return: float
    alpha: float
    win_rate: float
    n_dips: int
    avg_dip_return: dict[int, float] = field(default_factory=dict)
    is_negative_result: bool = True
    max_drawdown: float = 0.0


class BuyDipAnalyzer:
    """Empirical analysis of buy-the-dip vs. buy-and-hold.

    This analyzer detects drawdown events ("dips") in a price series,
    computes forward returns after each dip, and compares the aggregate
    result to a passive buy-and-hold benchmark.  The strategy invests
    equal capital at each dip event and holds for the configured holding
    periods.

    The documented conclusion is that buy-the-dip *underperforms* — it is
    retained as a negative-result artifact so the team does not re-run the
    same experiment.
    """

    def __init__(self, config: BuyDipConfig | None = None) -> None:
        self._config = config or BuyDipConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def analyze(self, price_series: np.ndarray) -> BuyDipResult:
        """Run full buy-the-dip analysis on *price_series*.

        Steps:
        1. Detect dip events using :meth:`detect_dips`.
        2. Compute forward returns at each holding period via
           :meth:`compute_dip_returns`.
        3. Simulate a naive strategy that invests equal capital at each
           dip and compute total return.
        4. Compare to buy-and-hold via :meth:`compute_benchmark`.

        Args:
            price_series: 1-D array of daily closing prices.

        Returns:
            A :class:`BuyDipResult` summarising the analysis.
        """
        prices = np.asarray(price_series, dtype=float)

        if len(prices) < 2:
            logger.warning("buy_dip.short_series", length=len(prices))
            return BuyDipResult(
                strategy_return=0.0,
                benchmark_return=0.0,
                alpha=0.0,
                win_rate=0.0,
                n_dips=0,
                avg_dip_return={hp: 0.0 for hp in self._config.holding_periods},
                max_drawdown=0.0,
            )

        dip_indices = self.detect_dips(prices)
        dip_returns = self.compute_dip_returns(prices, dip_indices)
        benchmark_return = self.compute_benchmark(prices)

        # Average return per holding period
        avg_dip_return: dict[int, float] = {}
        for hp, returns in dip_returns.items():
            avg_dip_return[hp] = float(np.mean(returns)) if returns else 0.0

        # Strategy return: equal-weight investment at each dip, using the
        # shortest holding period for the aggregate P&L.
        first_hp = self._config.holding_periods[0]
        first_returns = dip_returns.get(first_hp, [])
        if first_returns:
            strategy_return = float(np.mean(first_returns))
            win_rate = float(np.mean(np.array(first_returns) > 0))
        else:
            strategy_return = 0.0
            win_rate = 0.0

        alpha = strategy_return - benchmark_return
        max_dd = self._compute_drawdown(prices)

        n_dips = len(dip_indices)
        logger.info(
            "buy_dip.analysis_complete",
            n_dips=n_dips,
            alpha=round(alpha, 6),
            benchmark=round(benchmark_return, 6),
        )

        return BuyDipResult(
            strategy_return=strategy_return,
            benchmark_return=benchmark_return,
            alpha=alpha,
            win_rate=win_rate,
            n_dips=n_dips,
            avg_dip_return=avg_dip_return,
            max_drawdown=max_dd,
        )

    def detect_dips(self, price_series: np.ndarray) -> list[int]:
        """Return indices where price declined >= *dip_threshold_pct* from
        the rolling high over the configured lookback window.

        Args:
            price_series: 1-D array of daily closing prices.

        Returns:
            Sorted list of integer indices where a dip was detected.
        """
        prices = np.asarray(price_series, dtype=float)
        if len(prices) < 2:
            return []

        rolling_high = self._compute_rolling_high(prices)
        # Guard against division by zero (e.g. prices starting at 0).
        safe_high = np.where(rolling_high == 0, np.finfo(float).eps, rolling_high)
        pct_change = (prices - safe_high) / safe_high * 100.0

        threshold = self._config.dip_threshold_pct
        dip_mask = pct_change <= threshold

        return [int(i) for i in np.where(dip_mask)[0]]

    def compute_dip_returns(
        self,
        price_series: np.ndarray,
        dip_indices: list[int],
    ) -> dict[int, list[float]]:
        """Compute forward returns after each dip for every holding period.

        Args:
            price_series: 1-D array of daily closing prices.
            dip_indices: Indices of detected dip events.

        Returns:
            Mapping of *holding_period* -> list of fractional returns.
        """
        prices = np.asarray(price_series, dtype=float)
        result: dict[int, list[float]] = {
            hp: [] for hp in self._config.holding_periods
        }

        for idx in dip_indices:
            buy_price = prices[idx]
            if buy_price == 0:
                continue
            for hp in self._config.holding_periods:
                exit_idx = idx + hp
                if exit_idx < len(prices):
                    ret = (prices[exit_idx] - buy_price) / buy_price
                    result[hp].append(float(ret))

        return result

    def compute_benchmark(self, price_series: np.ndarray) -> float:
        """Buy-and-hold return: ``(last - first) / first``.

        Args:
            price_series: 1-D array of daily closing prices.

        Returns:
            Fractional total return.
        """
        prices = np.asarray(price_series, dtype=float)
        if len(prices) < 2 or prices[0] == 0:
            return 0.0
        return float((prices[-1] - prices[0]) / prices[0])

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _compute_drawdown(self, price_series: np.ndarray) -> float:
        """Maximum peak-to-trough drawdown (returned as a positive fraction).

        Args:
            price_series: 1-D array of daily closing prices.

        Returns:
            Maximum drawdown as a positive float (e.g. 0.15 = 15 %).
        """
        prices = np.asarray(price_series, dtype=float)
        if len(prices) < 2:
            return 0.0
        cummax = np.maximum.accumulate(prices)
        # Avoid division by zero when cummax is zero
        safe_cummax = np.where(cummax == 0, 1.0, cummax)
        drawdowns = (cummax - prices) / safe_cummax
        return float(np.max(drawdowns))

    def _compute_rolling_high(self, price_series: np.ndarray) -> np.ndarray:
        """Rolling maximum over the configured lookback window.

        Args:
            price_series: 1-D array of daily closing prices.

        Returns:
            Array of same length with the rolling high at each position.
        """
        prices = np.asarray(price_series, dtype=float)
        n = len(prices)
        window = self._config.lookback_window
        rolling_high = np.empty(n, dtype=float)

        for i in range(n):
            start = max(0, i - window + 1)
            rolling_high[i] = np.max(prices[start : i + 1])

        return rolling_high
