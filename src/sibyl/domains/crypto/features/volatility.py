"""Volatility feature extraction for crypto models.

Extracted from CryptoFeatureExtractor to reduce extractor.py size.
"""

from __future__ import annotations

import math
from collections.abc import Callable

import numpy as np


def extract_volatility_features(
    close: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    bars_fn: Callable,
) -> dict[str, float]:
    """Realized vol and Parkinson estimator.

    Args:
        close: Close price array.
        high: High price array.
        low: Low price array.
        bars_fn: Callable mapping day-count to bar-count.

    Returns:
        Dict of volatility feature names to values.
    """
    features: dict[str, float] = {}
    log_returns = np.diff(np.log(close))

    for name, days in [("vol_1d", 1), ("vol_7d", 7), ("vol_30d", 30), ("vol_90d", 90)]:
        window = bars_fn(days)
        if len(log_returns) >= window:
            features[name] = float(np.std(log_returns[-window:]))
        else:
            features[name] = float("nan")

    # Vol-of-vol: std of rolling 7-day vol
    b7 = bars_fn(7)
    b30 = bars_fn(30)
    if len(log_returns) >= b30:
        rolling_vols = [
            np.std(log_returns[i : i + b7])
            for i in range(len(log_returns) - b30, len(log_returns) - b7 + 1)
        ]
        features["vol_of_vol"] = float(np.std(rolling_vols)) if rolling_vols else float("nan")
    else:
        features["vol_of_vol"] = float("nan")

    # Parkinson volatility (uses high/low range)
    b7_p = bars_fn(7)
    if len(high) >= b7_p:
        hl_ratio = np.log(high[-b7_p:] / np.maximum(low[-b7_p:], 1e-10))
        features["parkinson_vol"] = float(np.sqrt(np.mean(hl_ratio**2) / (4 * math.log(2))))
    else:
        features["parkinson_vol"] = float("nan")

    return features
