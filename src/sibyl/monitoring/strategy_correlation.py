"""Multi-strategy pairwise correlation monitor.

Tracks per-strategy PnL streams and alerts when any pair exceeds
the maximum correlation threshold (default |0.4|). Uncorrelated
strategies provide drawdown reduction — the primary value of
multi-strategy allocation.

Reference: r/algotrading #10 — max |0.4| correlation.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class StrategyCorrelationConfig:
    """Configuration for strategy correlation monitoring."""

    max_correlation: float = 0.4
    lookback_trades: int = 100
    check_interval: int = 50  # check every N records


class StrategyCorrelationMonitor:
    """Monitor pairwise correlations between trading strategies.

    Records per-strategy PnL observations and periodically checks
    all pairwise Pearson correlations. Returns pairs that exceed
    the configured threshold.

    Usage::

        monitor = StrategyCorrelationMonitor()
        monitor.record("mean_reversion", 5.0)
        monitor.record("directional", -2.0)
        alerts = monitor.check()  # [(strat_a, strat_b, corr)]
    """

    def __init__(self, config: StrategyCorrelationConfig | None = None) -> None:
        self._config = config or StrategyCorrelationConfig()
        self._buffers: dict[str, deque[float]] = {}
        self._record_count: int = 0

    def record(self, strategy_name: str, pnl: float) -> None:
        """Append a PnL observation for a strategy."""
        if strategy_name not in self._buffers:
            self._buffers[strategy_name] = deque(
                maxlen=self._config.lookback_trades,
            )
        self._buffers[strategy_name].append(pnl)
        self._record_count += 1

    def check(self) -> list[tuple[str, str, float]]:
        """Check all pairwise correlations.

        Returns list of (strategy_a, strategy_b, correlation) tuples
        where |correlation| > max_correlation threshold.
        """
        alerts: list[tuple[str, str, float]] = []
        names = sorted(self._buffers.keys())

        for i, name_a in enumerate(names):
            for name_b in names[i + 1 :]:
                buf_a = self._buffers[name_a]
                buf_b = self._buffers[name_b]
                # Need at least 10 overlapping observations
                n = min(len(buf_a), len(buf_b))
                if n < 10:
                    continue
                corr = self._pearson(
                    list(buf_a)[-n:],
                    list(buf_b)[-n:],
                )
                if abs(corr) > self._config.max_correlation:
                    alerts.append((name_a, name_b, corr))
                    logger.warning(
                        "Strategy correlation alert: %s × %s = %.3f (threshold ±%.2f)",
                        name_a,
                        name_b,
                        corr,
                        self._config.max_correlation,
                    )
        return alerts

    @staticmethod
    def _pearson(x: list[float], y: list[float]) -> float:
        """Compute Pearson correlation coefficient."""
        n = len(x)
        if n < 2:
            return 0.0
        mean_x = sum(x) / n
        mean_y = sum(y) / n
        cov = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y))
        var_x = sum((a - mean_x) ** 2 for a in x)
        var_y = sum((b - mean_y) ** 2 for b in y)
        denom = math.sqrt(var_x * var_y)
        if denom < 1e-10:
            return 0.0
        return cov / denom

    @property
    def strategy_names(self) -> list[str]:
        """List of tracked strategy names."""
        return sorted(self._buffers.keys())
