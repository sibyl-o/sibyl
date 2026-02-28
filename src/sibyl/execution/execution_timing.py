"""Execution timing analytics with liquidity profiling.

Tracks per-contract-type volume, spread, and fill-rate by hour-of-day.
Recommends whether to execute immediately or defer to a higher-liquidity
window within a configurable max deferral horizon.

Usage::

    ana = ExecutionTimingAnalyzer(max_deferral_hours=6)
    ana.record_fill("crypto", hour=14, day_of_week=1, ...)
    delay = ana.optimal_delay_hours("crypto", current_hour=3, ...)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class LiquidityProfile:
    """Hourly liquidity profile for a contract type."""

    hourly_volume: list[float] = field(default_factory=lambda: [0.0] * 24)
    hourly_fill_rate: list[float] = field(default_factory=lambda: [0.0] * 24)
    hourly_spread: list[float] = field(default_factory=lambda: [0.0] * 24)

    @classmethod
    def empty(cls) -> LiquidityProfile:
        return cls()

    def normalized(self) -> LiquidityProfile:
        """Return a copy with volumes normalized so the mean is 1.0."""
        total = sum(self.hourly_volume)
        if total <= 0:
            return LiquidityProfile(
                hourly_volume=[0.0] * 24,
                hourly_fill_rate=list(self.hourly_fill_rate),
                hourly_spread=list(self.hourly_spread),
            )
        mean_vol = total / 24.0
        return LiquidityProfile(
            hourly_volume=[v / mean_vol for v in self.hourly_volume],
            hourly_fill_rate=list(self.hourly_fill_rate),
            hourly_spread=list(self.hourly_spread),
        )

    def best_hour(self) -> int:
        """Return the hour with the highest volume."""
        return int(max(range(24), key=lambda h: self.hourly_volume[h]))


class ExecutionTimingAnalyzer:
    """Tracks execution quality by hour and recommends deferral.

    Args:
        max_deferral_hours: Maximum hours to defer execution. Default 6.
        liquidity_threshold: Minimum volume fraction (vs best hour) to
            consider the current hour "liquid enough". Default 0.3.
    """

    def __init__(
        self,
        max_deferral_hours: int = 6,
        liquidity_threshold: float = 0.3,
    ) -> None:
        self._max_deferral = max_deferral_hours
        self._liq_threshold = liquidity_threshold
        # {contract_type: {hour: [volume_sum, fill_rate_sum, spread_sum, count]}}
        self._data: dict[str, dict[int, list[float]]] = {}

    def record_fill(
        self,
        contract_type: str,
        hour: int,
        day_of_week: int,
        fill_rate: float,
        spread_bps: float,
        volume: float,
    ) -> None:
        """Record an execution observation."""
        if contract_type not in self._data:
            self._data[contract_type] = {}
        bucket = self._data[contract_type]
        if hour not in bucket:
            bucket[hour] = [0.0, 0.0, 0.0, 0.0]
        bucket[hour][0] += volume
        bucket[hour][1] += fill_rate
        bucket[hour][2] += spread_bps
        bucket[hour][3] += 1.0

    def get_profile(self, contract_type: str) -> LiquidityProfile:
        """Build a LiquidityProfile from recorded observations."""
        if contract_type not in self._data:
            return LiquidityProfile.empty()

        bucket = self._data[contract_type]
        volumes = [0.0] * 24
        fill_rates = [0.0] * 24
        spreads = [0.0] * 24

        for h in range(24):
            if h in bucket and bucket[h][3] > 0:
                count = bucket[h][3]
                volumes[h] = bucket[h][0] / count
                fill_rates[h] = bucket[h][1] / count
                spreads[h] = bucket[h][2] / count

        return LiquidityProfile(
            hourly_volume=volumes,
            hourly_fill_rate=fill_rates,
            hourly_spread=spreads,
        )

    def optimal_delay_hours(
        self,
        contract_type: str,
        current_hour: int,
        current_dow: int,
        is_time_critical: bool = False,
    ) -> int:
        """Recommend how many hours to defer execution.

        Returns 0 if the current hour is already liquid or if no data
        exists. Returns > 0 to suggest deferral to a better window.

        Args:
            contract_type: Type of contract (e.g., "crypto", "nfl").
            current_hour: Current hour (0-23).
            current_dow: Current day of week (0=Mon, 6=Sun).
            is_time_critical: If True, always returns 0.
        """
        if is_time_critical:
            return 0

        profile = self.get_profile(contract_type)
        max_vol = max(profile.hourly_volume)
        if max_vol <= 0:
            return 0

        current_vol = profile.hourly_volume[current_hour]
        if current_vol >= max_vol * self._liq_threshold:
            return 0

        # Search forward for a better window within max_deferral
        best_delay = 0
        best_vol = current_vol
        for d in range(1, self._max_deferral + 1):
            candidate_hour = (current_hour + d) % 24
            candidate_vol = profile.hourly_volume[candidate_hour]
            if candidate_vol > best_vol:
                best_vol = candidate_vol
                best_delay = d

        return best_delay

    def save(self, path: str) -> None:
        """Save timing data to JSON."""
        serializable = {}
        for ct, bucket in self._data.items():
            serializable[ct] = {str(h): v for h, v in bucket.items()}
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(serializable, indent=2))

    @classmethod
    def load(cls, path: str) -> ExecutionTimingAnalyzer:
        """Load timing data from JSON."""
        raw = json.loads(Path(path).read_text())
        ana = cls()
        for ct, bucket in raw.items():
            ana._data[ct] = {int(h): v for h, v in bucket.items()}
        return ana
