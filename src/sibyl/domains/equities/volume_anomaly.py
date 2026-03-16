"""Relative volume anomaly and sector breadth signal detector.

Detects unusual volume activity for individual stocks and measures
sector-level breadth (fraction of stocks with above-average volume).
Combines both into a composite signal for event-driven trading.

Academic basis:
    Llorente, Michaely, Saar & Wang (2002) — Volume and informed trading.
    Campbell, Grossman & Wang (1993) — Volume and serial correlation in
    stock returns: high volume predicts reversals when driven by hedging.

Usage::

    detector = VolumeAnomalyDetector()
    signal = detector.detect(volume_history)
    signal_with_sector = detector.detect_with_sector(
        volume_history, sector_volumes={"AAPL": vols_a, "MSFT": vols_m}
    )
    features = detector.extract_features(volume_history, sector_volumes)
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class VolumeAnomalyConfig:
    """Configuration for volume anomaly detection.

    Attributes:
        lookback_days: Rolling window for average/std computation.
        z_threshold: Absolute z-score above which volume is anomalous.
        breadth_threshold: Fraction of sector stocks with above-avg volume
            required for a broad sector signal.
        decay_rate: Exponential decay for weighting recent observations.
    """

    lookback_days: int = 20
    z_threshold: float = 2.0
    breadth_threshold: float = 0.6
    decay_rate: float = 0.95


@dataclass
class VolumeAnomalySignal:
    """Volume anomaly detection result.

    Attributes:
        relative_volume: Current volume divided by rolling average.
        volume_z: Z-score of current volume vs lookback window.
        sector_breadth: Fraction of sector stocks with above-avg volume.
        composite_signal: Weighted combination of z-score and breadth.
        is_anomaly: Whether absolute z-score exceeds the threshold.
    """

    relative_volume: float
    volume_z: float
    sector_breadth: float
    composite_signal: float
    is_anomaly: bool


class VolumeAnomalyDetector:
    """Detect volume anomalies and sector breadth signals.

    Parameters:
        config: Optional :class:`VolumeAnomalyConfig`. Uses defaults if *None*.
    """

    def __init__(self, config: VolumeAnomalyConfig | None = None) -> None:
        self.config = config or VolumeAnomalyConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def detect(self, volume_history: np.ndarray) -> VolumeAnomalySignal:
        """Detect volume anomaly for a single stock (no sector breadth).

        Args:
            volume_history: Array of daily volumes, most recent last.

        Returns:
            :class:`VolumeAnomalySignal` with ``sector_breadth=0.0``.
        """
        volumes = np.asarray(volume_history, dtype=np.float64)
        rel_vol = self._compute_relative_volume(volumes)
        vol_z = self._compute_volume_z(volumes)
        composite = self._compute_composite(vol_z, 0.0)
        is_anomaly = abs(vol_z) > self.config.z_threshold

        return VolumeAnomalySignal(
            relative_volume=rel_vol,
            volume_z=vol_z,
            sector_breadth=0.0,
            composite_signal=composite,
            is_anomaly=is_anomaly,
        )

    def detect_with_sector(
        self,
        volume_history: np.ndarray,
        sector_volumes: dict[str, np.ndarray],
    ) -> VolumeAnomalySignal:
        """Detect volume anomaly with sector breadth.

        Args:
            volume_history: Array of daily volumes for the target stock.
            sector_volumes: Mapping of ticker to volume arrays for all
                stocks in the same sector.

        Returns:
            :class:`VolumeAnomalySignal` with full sector breadth.
        """
        volumes = np.asarray(volume_history, dtype=np.float64)
        rel_vol = self._compute_relative_volume(volumes)
        vol_z = self._compute_volume_z(volumes)
        breadth = self._compute_sector_breadth(sector_volumes)
        composite = self._compute_composite(vol_z, breadth)
        is_anomaly = abs(vol_z) > self.config.z_threshold

        return VolumeAnomalySignal(
            relative_volume=rel_vol,
            volume_z=vol_z,
            sector_breadth=breadth,
            composite_signal=composite,
            is_anomaly=is_anomaly,
        )

    def extract_features(
        self,
        volume_history: np.ndarray,
        sector_volumes: dict[str, np.ndarray] | None = None,
    ) -> dict[str, float]:
        """Flat feature dict for downstream models.

        Args:
            volume_history: Daily volume array.
            sector_volumes: Optional sector volume mapping.

        Returns:
            Dict with keys ``vol_relative``, ``vol_z``, ``vol_sector_breadth``,
            ``vol_composite``, ``vol_is_anomaly``.
        """
        if sector_volumes is not None:
            signal = self.detect_with_sector(volume_history, sector_volumes)
        else:
            signal = self.detect(volume_history)

        return {
            "vol_relative": signal.relative_volume,
            "vol_z": signal.volume_z,
            "vol_sector_breadth": signal.sector_breadth,
            "vol_composite": signal.composite_signal,
            "vol_is_anomaly": float(signal.is_anomaly),
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _compute_relative_volume(self, volumes: np.ndarray) -> float:
        """Current volume / rolling average over lookback window.

        Returns 0.0 for empty arrays or zero average.
        """
        if len(volumes) < 1:
            return 0.0

        current = float(volumes[-1])
        # Exclude current bar from the baseline to avoid self-inclusion bias.
        history = volumes[-(self.config.lookback_days + 1) : -1] if len(volumes) > 1 else volumes
        avg = float(np.mean(history)) if len(history) > 0 else 0.0

        if avg == 0.0:
            return 0.0

        return current / avg

    def _compute_volume_z(self, volumes: np.ndarray) -> float:
        """Z-score of current volume vs lookback window.

        Returns 0.0 for arrays shorter than 2, zero std, or zero volumes.
        """
        if len(volumes) < 2:
            return 0.0

        # Exclude current bar from baseline to avoid self-inclusion bias.
        history = (
            volumes[-(self.config.lookback_days + 1) : -1] if len(volumes) > 2 else volumes[:-1]
        )
        current = float(volumes[-1])
        mean = float(np.mean(history))
        std = float(np.std(history, ddof=1)) if len(history) > 1 else 0.0

        if std == 0.0:
            return 0.0

        return (current - mean) / std

    def _compute_sector_breadth(self, sector_volumes: dict[str, np.ndarray]) -> float:
        """Fraction of sector stocks with current volume above their own average.

        Each stock's current volume (last element) is compared to its own
        rolling average over the lookback window. Returns 0.0 if no stocks
        have sufficient data.
        """
        if not sector_volumes:
            return 0.0

        above_count = 0
        total_count = 0

        for ticker, vols in sector_volumes.items():
            arr = np.asarray(vols, dtype=np.float64)
            if len(arr) < 1:
                continue

            total_count += 1
            current = float(arr[-1])
            # Exclude current bar from baseline.
            history = arr[-(self.config.lookback_days + 1) : -1] if len(arr) > 1 else arr
            avg = float(np.mean(history)) if len(history) > 0 else 0.0

            if avg > 0.0 and current > avg:
                above_count += 1

        if total_count == 0:
            return 0.0

        return above_count / total_count

    def _compute_composite(self, volume_z: float, breadth: float) -> float:
        """Weighted composite: 0.7 * normalized_z + 0.3 * breadth.

        The z-score is normalized via tanh to map it to [-1, 1] before
        combining with the [0, 1] breadth fraction.
        """
        z_normalized = float(np.tanh(volume_z))
        return 0.7 * z_normalized + 0.3 * breadth
