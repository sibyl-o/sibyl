"""VPIN (Volume-synchronized PIN) toxicity gate.

Estimates the probability of informed trading from trade flow imbalance
in volume-synchronized buckets (Easley, Lopez de Prado, O'Hara 2012).

High VPIN -> toxic order flow -> our limit orders get adversely selected.
Gate blocks or scales position sizes when toxicity exceeds threshold.

Usage::

    estimator = VPINEstimator(config)
    estimator.update(price_cents=50, volume=5, side="buy")
    result = estimator.check()
    if not result.approved:
        logger.warning("VPIN toxicity block: %.2f", estimator.vpin)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class VPINConfig:
    """Configuration for the VPIN toxicity estimator."""

    bucket_volume: int = 50  # Contracts per volume bucket
    n_buckets: int = 50  # Rolling window of buckets
    toxicity_threshold: float = 0.7  # Block above this VPIN
    scale_threshold: float = 0.5  # Scale between this and toxicity
    min_scale: float = 0.3  # Floor when scaling

    def __post_init__(self) -> None:
        if self.bucket_volume <= 0:
            raise ValueError(f"bucket_volume must be > 0, got {self.bucket_volume}")
        if self.n_buckets <= 0:
            raise ValueError(f"n_buckets must be > 0, got {self.n_buckets}")
        if not (0 < self.toxicity_threshold <= 1):
            raise ValueError(f"toxicity_threshold must be in (0, 1], got {self.toxicity_threshold}")
        if not (0 <= self.scale_threshold < self.toxicity_threshold):
            raise ValueError(
                f"scale_threshold ({self.scale_threshold}) must be "
                f"< toxicity_threshold ({self.toxicity_threshold})"
            )


@dataclass
class VPINCheckResult:
    """Result from VPIN toxicity check."""

    approved: bool
    vpin: float = float("nan")
    reason: str = ""
    scaled: bool = False
    scale: float = 1.0


class BulkVolumeClassifier:
    """Probabilistic buy/sell volume classification via normal CDF.

    Easley, Lopez de Prado, O'Hara (2012): V_buy = V * Phi(dP / sigma)
    where Phi is the standard normal CDF, sigma is rolling price change vol.
    """

    def __init__(self, vol_window: int = 50) -> None:
        if vol_window < 2:
            raise ValueError(f"vol_window must be >= 2, got {vol_window}")
        self._vol_window = vol_window
        self._changes: deque[float] = deque(maxlen=vol_window)
        self._sigma: float = 0.0

    @property
    def sigma(self) -> float:
        """Current rolling volatility of price changes."""
        return self._sigma

    def update_vol(self, price_change: float) -> None:
        """Update rolling volatility with a new price change observation."""
        self._changes.append(price_change)
        if len(self._changes) >= 2:
            arr = list(self._changes)
            mean = sum(arr) / len(arr)
            var = sum((x - mean) ** 2 for x in arr) / len(arr)
            self._sigma = math.sqrt(max(var, 1e-20))

    def classify(self, price_change: float, volume: float) -> tuple[float, float]:
        """Classify volume into (buy_volume, sell_volume) using BVC.

        Returns:
            Tuple of (buy_volume, sell_volume). If sigma is zero or
            not enough observations, falls back to 50/50 split.
        """
        if self._sigma < 1e-15 or len(self._changes) < 2:
            if self._sigma < 1e-10 and len(self._changes) >= 2:
                logger.debug(
                    "BVC sigma near-zero (%.2e) with %d observations — insufficient price movement",
                    self._sigma,
                    len(self._changes),
                )
            half = volume / 2.0
            return (half, half)

        # Phi(dP / sigma) via erfc: Phi(x) = 0.5 * erfc(-x / sqrt(2))
        z = price_change / self._sigma
        phi = 0.5 * math.erfc(-z / math.sqrt(2.0))

        if abs(z) > 3:
            logger.debug(
                "BVC extreme z-score: %.2f (sigma=%.4f, dP=%.4f) — heavily directional flow",
                z,
                self._sigma,
                price_change,
            )

        buy_vol = volume * phi
        sell_vol = volume * (1.0 - phi)
        return (buy_vol, sell_vol)


class VPINEstimator:
    """Volume-synchronized Probability of Informed Trading estimator.

    Aggregates trades into fixed-volume buckets.  In each bucket, the
    volume imbalance |V_buy - V_sell| / V_total estimates the fraction
    of informed trading.  VPIN is the rolling mean over n_buckets.
    """

    def __init__(
        self,
        config: VPINConfig | None = None,
        *,
        classification: str = "tick",
    ) -> None:
        if classification not in ("tick", "bvc"):
            raise ValueError(f"classification must be 'tick' or 'bvc', got {classification!r}")
        self._config = config or VPINConfig()
        self._classification = classification
        self._buckets: deque[float] = deque(maxlen=self._config.n_buckets)
        self._buy_volume: float = 0.0
        self._sell_volume: float = 0.0
        self._bvc: BulkVolumeClassifier | None = (
            BulkVolumeClassifier() if classification == "bvc" else None
        )

    @property
    def vpin(self) -> float:
        """Current VPIN estimate.  NaN if insufficient buckets."""
        if len(self._buckets) < self._config.n_buckets:
            return float("nan")
        return sum(self._buckets) / len(self._buckets)

    def update(
        self,
        price_cents: int,
        volume: int,
        side: str = "",
        *,
        price_change: float = 0.0,
    ) -> None:
        """Process a trade tick.

        For tick classification (default): pass side="buy" or "sell".
        For BVC classification: pass price_change (delta from previous price).
        """
        if self._classification == "bvc" and self._bvc is not None:
            buy_v, sell_v = self._bvc.classify(price_change, volume)
            self._bvc.update_vol(price_change)  # update AFTER classification
            self._buy_volume += buy_v
            self._sell_volume += sell_v
            logger.debug(
                "VPIN update (bvc): sigma=%.4f dP=%.2f buy=%.1f sell=%.1f",
                self._bvc.sigma,
                price_change,
                buy_v,
                sell_v,
            )
        else:
            if side == "buy":
                self._buy_volume += volume
            else:
                self._sell_volume += volume

        total = self._buy_volume + self._sell_volume
        while total >= self._config.bucket_volume:
            bucket_total = self._config.bucket_volume
            frac = bucket_total / total
            buy_in_bucket = self._buy_volume * frac
            sell_in_bucket = self._sell_volume * frac

            imbalance = abs(buy_in_bucket - sell_in_bucket) / bucket_total
            self._buckets.append(imbalance)
            logger.debug(
                "VPIN bucket complete: imbalance=%.3f n_buckets=%d rolling_vpin=%.3f",
                imbalance,
                len(self._buckets),
                sum(self._buckets) / len(self._buckets),
            )

            self._buy_volume -= buy_in_bucket
            self._sell_volume -= sell_in_bucket
            self._buy_volume = max(0.0, self._buy_volume)
            self._sell_volume = max(0.0, self._sell_volume)
            total = self._buy_volume + self._sell_volume

    def check(self) -> VPINCheckResult:
        """Check current VPIN against thresholds."""
        v = self.vpin
        cfg = self._config

        bvc_sigma = self._bvc.sigma if self._bvc is not None else 0.0
        logger.info(
            "VPIN check: vpin=%.3f n_buckets=%d/%d sigma=%.4f mode=%s",
            v if not math.isnan(v) else -1.0,
            len(self._buckets),
            cfg.n_buckets,
            bvc_sigma,
            self._classification,
        )

        if math.isnan(v):
            return VPINCheckResult(
                approved=True,
                vpin=v,
                reason="insufficient_data",
            )

        if v >= cfg.toxicity_threshold:
            logger.info("VPIN toxicity block: %.3f >= %.3f", v, cfg.toxicity_threshold)
            return VPINCheckResult(
                approved=False,
                vpin=v,
                reason=f"vpin_toxic ({v:.3f} >= {cfg.toxicity_threshold})",
            )

        if v >= cfg.scale_threshold:
            spread = cfg.toxicity_threshold - cfg.scale_threshold
            t = (v - cfg.scale_threshold) / spread if spread > 0 else 1.0
            scale = 1.0 - t * (1.0 - cfg.min_scale)
            return VPINCheckResult(
                approved=True,
                vpin=v,
                scaled=True,
                scale=scale,
                reason=f"vpin_elevated ({v:.3f}, scale={scale:.2f})",
            )

        return VPINCheckResult(
            approved=True,
            vpin=v,
            reason="vpin_ok",
        )

    def diagnostics(self) -> dict:
        """Return a snapshot of VPIN estimator state for monitoring/debugging.

        Useful for inspecting VPIN behavior without enabling the gate.
        """
        bvc_sigma = self._bvc.sigma if self._bvc is not None else 0.0
        imbalances = list(self._buckets)
        return {
            "vpin": self.vpin,
            "n_buckets": len(self._buckets),
            "n_buckets_required": self._config.n_buckets,
            "sigma": bvc_sigma,
            "buy_volume": self._buy_volume,
            "sell_volume": self._sell_volume,
            "classification": self._classification,
            "last_imbalances": imbalances[-5:] if imbalances else [],
        }

    def reset(self) -> None:
        """Clear all accumulated state."""
        self._buckets.clear()
        self._buy_volume = 0.0
        self._sell_volume = 0.0
