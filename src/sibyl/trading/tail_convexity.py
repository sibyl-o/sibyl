"""Cross-asset tail convexity scoring via Tail Richness Ratio (TRR).

Computes TRR = implied_tail_vol / realized_tail_vol to identify when
option-implied tails are overpriced relative to realized tail risk.
TRR > 1 signals a convexity premium worth harvesting; TRR < 1 signals
cheap tails (risk of under-pricing blow-ups).

Reference: cross-asset-tail-convexity-score [strategy, P2].
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TailConvexityConfig:
    """Configuration for tail convexity scoring."""

    trr_rich_threshold: float = 1.20
    trr_cheap_threshold: float = 0.85
    realized_tail_percentile: float = 5.0
    realized_window: int = 60
    implied_tail_method: str = "put_wing"
    vix_mult_for_tail: float = 1.5
    trr_weight: float = 0.6
    skew_weight: float = 0.2
    kurtosis_weight: float = 0.2
    max_history: int = 252


@dataclass(frozen=True)
class TailConvexityScore:
    """Result of tail convexity analysis."""

    trr: float
    regime: str
    realized_tail_vol: float
    implied_tail_vol: float
    composite_score: float
    skew_z: float
    kurtosis_z: float
    sell_signal: bool
    n_observations: int

    @property
    def is_rich(self) -> bool:
        return self.regime == "rich"

    @property
    def is_cheap(self) -> bool:
        return self.regime == "cheap"


class TailConvexityScorer:
    """Compute TRR and tail convexity scores from return and vol data.

    Stateful: maintains a rolling window of returns for realized tail
    estimation. Implied tail vol is provided externally.
    """

    def __init__(self, config: TailConvexityConfig | None = None) -> None:
        self._config = config or TailConvexityConfig()
        self._returns: deque[float] = deque(maxlen=self._config.max_history)

    @property
    def config(self) -> TailConvexityConfig:
        return self._config

    def add_return(self, daily_return: float) -> None:
        self._returns.append(daily_return)

    def add_returns(self, returns: list[float] | np.ndarray) -> None:
        for r in returns:
            self._returns.append(float(r))

    @property
    def n_observations(self) -> int:
        return len(self._returns)

    def score(
        self,
        implied_tail_vol: float,
        *,
        vix: float | None = None,
    ) -> TailConvexityScore:
        cfg = self._config

        if implied_tail_vol <= 0 and vix is not None and vix > 0:
            implied_tail_vol = vix * cfg.vix_mult_for_tail / 100.0
        if implied_tail_vol <= 0:
            implied_tail_vol = 0.20

        realized = self._compute_realized_tail_vol()
        trr = implied_tail_vol / realized if realized > 0 else float("nan")
        regime = self._classify_regime(trr)
        skew_z = self._skewness_z()
        kurtosis_z = self._kurtosis_z()
        composite = self._composite_score(trr, skew_z, kurtosis_z)
        sell_signal = not math.isnan(trr) and trr > cfg.trr_rich_threshold

        return TailConvexityScore(
            trr=round(trr, 4) if not math.isnan(trr) else float("nan"),
            regime=regime,
            realized_tail_vol=round(realized, 6),
            implied_tail_vol=round(implied_tail_vol, 6),
            composite_score=round(composite, 4),
            skew_z=round(skew_z, 4),
            kurtosis_z=round(kurtosis_z, 4),
            sell_signal=sell_signal,
            n_observations=len(self._returns),
        )

    def _compute_realized_tail_vol(self) -> float:
        cfg = self._config
        if len(self._returns) < 10:
            return 0.20

        arr = np.array(list(self._returns))
        if len(arr) > cfg.realized_window:
            arr = arr[-cfg.realized_window :]

        threshold = np.percentile(arr, cfg.realized_tail_percentile)
        tail_returns = arr[arr <= threshold]

        if len(tail_returns) < 3:
            return float(np.std(arr, ddof=1) * math.sqrt(252))

        return float(np.std(tail_returns, ddof=1) * math.sqrt(252))

    def _classify_regime(self, trr: float) -> str:
        if math.isnan(trr):
            return "neutral"
        cfg = self._config
        if trr > cfg.trr_rich_threshold:
            return "rich"
        if trr < cfg.trr_cheap_threshold:
            return "cheap"
        return "neutral"

    def _skewness_z(self) -> float:
        if len(self._returns) < 10:
            return 0.0
        arr = np.array(list(self._returns))
        n = len(arr)
        mean = float(np.mean(arr))
        std = float(np.std(arr, ddof=1))
        if std == 0:
            return 0.0
        skew = float(np.mean(((arr - mean) / std) ** 3))
        se = math.sqrt(6.0 / n)
        return skew / se if se > 0 else 0.0

    def _kurtosis_z(self) -> float:
        if len(self._returns) < 10:
            return 0.0
        arr = np.array(list(self._returns))
        n = len(arr)
        mean = float(np.mean(arr))
        std = float(np.std(arr, ddof=1))
        if std == 0:
            return 0.0
        kurt = float(np.mean(((arr - mean) / std) ** 4)) - 3.0
        se = math.sqrt(24.0 / n)
        return kurt / se if se > 0 else 0.0

    def _composite_score(self, trr: float, skew_z: float, kurtosis_z: float) -> float:
        cfg = self._config
        if math.isnan(trr):
            return 0.5
        trr_component = 1.0 / (1.0 + math.exp(-(trr - 1.0) * 5.0))
        skew_component = 1.0 / (1.0 + math.exp(skew_z * 0.5))
        kurt_component = 1.0 / (1.0 + math.exp(kurtosis_z * 0.5))
        composite = (
            cfg.trr_weight * trr_component
            + cfg.skew_weight * skew_component
            + cfg.kurtosis_weight * kurt_component
        )
        return max(0.0, min(1.0, composite))

    def reset(self) -> None:
        self._returns.clear()
