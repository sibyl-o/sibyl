"""Credit spread regime gate based on HY OAS levels.

Deterministic classification of credit conditions:
  - State 0 (risk_on): OAS < 350 bps — normal spreads, full risk
  - State 1 (caution): 350-500 bps — elevated but not crisis
  - State 2 (risk_off): OAS > 500 bps — credit stress, reduce exposure

Pattern follows VolPercentileRegime: deterministic, no fit step.

Reference:
    Gilchrist & Zakrajsek (2012) — Credit spreads and business cycles.
    ICE BofA US High Yield OAS (BAMLH0A0HYM2) — standard risk indicator.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)

REGIME_RISK_ON = 0
REGIME_CAUTION = 1
REGIME_RISK_OFF = 2


@dataclass(frozen=True)
class CreditRegimeConfig:
    """Configuration for credit spread regime detection."""

    risk_on_threshold_bps: float = 350.0
    caution_threshold_bps: float = 500.0
    zscore_window: int = 252


class CreditRegimeDetector:
    """Deterministic credit spread regime detector.

    Classifies HY OAS level into risk_on / caution / risk_off.
    Optionally computes z-score against historical window.

    Usage::

        detector = CreditRegimeDetector()
        result = detector.classify(hy_oas_bps=400.0, history=hy_history)
        # result = {"credit_regime": 1, "hy_oas_bps": 400.0, "hy_oas_zscore": 0.5}
    """

    def __init__(self, config: CreditRegimeConfig | None = None) -> None:
        self._config = config or CreditRegimeConfig()

    @property
    def config(self) -> CreditRegimeConfig:
        return self._config

    def classify(
        self,
        hy_oas_bps: float,
        history: np.ndarray | None = None,
    ) -> dict[str, float]:
        """Classify credit regime from HY OAS.

        Args:
            hy_oas_bps: Current HY OAS in basis points.
            history: Optional 1D array of historical OAS values
                for z-score computation.

        Returns:
            Dict with credit_regime, hy_oas_bps, hy_oas_zscore.
        """
        cfg = self._config

        if hy_oas_bps < cfg.risk_on_threshold_bps:
            regime = REGIME_RISK_ON
        elif hy_oas_bps < cfg.caution_threshold_bps:
            regime = REGIME_CAUTION
        else:
            regime = REGIME_RISK_OFF

        # Z-score
        zscore = float("nan")
        if history is not None:
            hist = np.asarray(history, dtype=np.float64)
            hist = hist[np.isfinite(hist)]
            if len(hist) >= 10:
                mean = float(np.mean(hist))
                std = float(np.std(hist, ddof=1))
                if std > 1e-10:
                    zscore = (hy_oas_bps - mean) / std

        return {
            "credit_regime": float(regime),
            "hy_oas_bps": hy_oas_bps,
            "hy_oas_zscore": zscore,
        }
