"""Per-exchange rolling latency tracker with cost estimation.

Maintains a per-exchange ring buffer of API round-trip latency measurements
and computes rolling statistics (mean, median, p95, p99) on demand. The p95
latency is converted to an estimated slippage cost in basis points via a
configurable multiplier.

Usage::

    from sibyl.execution.latency_tracker import LatencyTracker, LatencyConfig

    tracker = LatencyTracker(LatencyConfig(window=200))
    tracker.record("kalshi", 45.2)
    tracker.record("kalshi", 62.1)
    stats = tracker.get_stats("kalshi")  # LatencyStats or None
    cost = tracker.estimated_cost_bps("kalshi")  # float
"""

from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class LatencyConfig:
    """Parameters for the latency tracker."""

    window: int = 200
    cost_multiplier_bps: float = 0.5
    high_latency_threshold_ms: float = 500.0

    def __post_init__(self) -> None:
        if self.window < 1:
            raise ValueError(f"window must be >= 1, got {self.window}")
        if self.cost_multiplier_bps < 0:
            raise ValueError(f"cost_multiplier_bps must be >= 0, got {self.cost_multiplier_bps}")
        if self.high_latency_threshold_ms <= 0:
            raise ValueError(
                f"high_latency_threshold_ms must be > 0, got {self.high_latency_threshold_ms}"
            )


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LatencyStats:
    """Snapshot of rolling latency statistics for a single exchange."""

    exchange: str
    count: int
    mean_ms: float
    median_ms: float
    p95_ms: float
    p99_ms: float
    estimated_cost_bps: float


# ---------------------------------------------------------------------------
# LatencyTracker
# ---------------------------------------------------------------------------


class LatencyTracker:
    """Per-exchange rolling latency tracker with cost estimation.

    Records API round-trip latency in milliseconds per exchange and
    computes percentile statistics over a sliding window.  The p95
    latency drives an estimated slippage cost in basis points:

        estimated_cost_bps = cost_multiplier_bps * p95 / 100.0

    The ``/ 100.0`` baseline means 100 ms latency contributes exactly
    ``cost_multiplier_bps`` of added cost.
    """

    def __init__(self, config: LatencyConfig | None = None) -> None:
        self._config = config or LatencyConfig()
        self._buffers: dict[str, deque[float]] = {}

    # ---- streaming updates -------------------------------------------------

    def record(self, exchange: str, latency_ms: float) -> None:
        """Append a latency observation for *exchange*.

        Negative values are clamped to 0.0.
        """
        latency_ms = max(latency_ms, 0.0)
        if latency_ms > self._config.high_latency_threshold_ms:
            logger.warning("High latency: %s %.1fms", exchange, latency_ms)
        if exchange not in self._buffers:
            self._buffers[exchange] = deque(maxlen=self._config.window)
        self._buffers[exchange].append(latency_ms)

    # ---- statistics --------------------------------------------------------

    def get_stats(self, exchange: str) -> LatencyStats | None:
        """Return rolling latency stats for *exchange*, or ``None``.

        Returns ``None`` if fewer than 2 observations are recorded
        (need at least 2 for meaningful percentiles).
        """
        buf = self._buffers.get(exchange)
        if buf is None or len(buf) < 2:
            return None
        return self._compute_stats(exchange, buf)

    def get_all_stats(self) -> dict[str, LatencyStats]:
        """Return stats for every exchange with >= 2 observations."""
        result: dict[str, LatencyStats] = {}
        for exchange, buf in self._buffers.items():
            if len(buf) >= 2:
                result[exchange] = self._compute_stats(exchange, buf)
        return result

    def estimated_cost_bps(self, exchange: str) -> float:
        """Return estimated slippage cost in bps, or 0.0 if no stats."""
        stats = self.get_stats(exchange)
        if stats is None:
            return 0.0
        return stats.estimated_cost_bps

    def is_high_latency(self, exchange: str) -> bool:
        """Return ``True`` if p95 exceeds the configured threshold.

        Returns ``False`` if no stats are available (fewer than 2 obs
        or unknown exchange).
        """
        stats = self.get_stats(exchange)
        if stats is None:
            return False
        return stats.p95_ms > self._config.high_latency_threshold_ms

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save tracker state to JSON."""
        data = {
            "config": asdict(self._config),
            "buffers": {ex: list(buf) for ex, buf in self._buffers.items()},
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> LatencyTracker:
        """Reconstruct a tracker from a JSON snapshot."""
        p = Path(path)
        raw = json.loads(p.read_text())

        config = LatencyConfig(**raw.get("config", {}))
        tracker = cls(config)
        for ex, vals in raw.get("buffers", {}).items():
            cleaned = [max(float(v), 0.0) for v in vals if isinstance(v, (int, float))]
            tracker._buffers[ex] = deque(cleaned, maxlen=config.window)
        return tracker

    # ---- internals ---------------------------------------------------------

    def _compute_stats(self, exchange: str, buf: deque[float]) -> LatencyStats:
        """Compute percentile statistics from a buffer.

        Percentile indices use floor(n * p), which is approximate for
        small windows (n < 20).  For n=10, p95 uses index 9 (max),
        and p99 also uses index 9 — so p95 == p99 for small buffers.
        This is acceptable for latency monitoring where we care about
        order-of-magnitude trends, not exact tail quantiles.
        """
        sorted_vals = sorted(buf)
        n = len(sorted_vals)
        mean = sum(buf) / n
        median = sorted_vals[n // 2]
        p95 = sorted_vals[min(int(n * 0.95), n - 1)]
        p99 = sorted_vals[min(int(n * 0.99), n - 1)]
        cost = self._config.cost_multiplier_bps * p95 / 100.0

        return LatencyStats(
            exchange=exchange,
            count=n,
            mean_ms=mean,
            median_ms=median,
            p95_ms=p95,
            p99_ms=p99,
            estimated_cost_bps=cost,
        )
