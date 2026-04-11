"""Momentum feature extraction for crypto models.

Extracted from CryptoFeatureExtractor to reduce extractor.py size.
"""

from __future__ import annotations

import math
from collections.abc import Callable

import numpy as np


def extract_momentum_features(
    close: np.ndarray,
    bars_fn: Callable,
) -> dict[str, float]:
    """Log returns at various lookback periods.

    Args:
        close: Close price array.
        bars_fn: Callable mapping day-count to bar-count (e.g. ``extractor._bars``).

    Returns:
        Dict of momentum feature names to values.
    """
    n = len(close)
    current = close[-1]
    features: dict[str, float] = {}

    # Map feature name to day-count; bars_fn scales to bar-count
    # for the configured interval (e.g., 7 days -> 168 bars at 1h).
    lookbacks_days: dict[str, float] = {
        "ret_1h": 1 / 24,
        "ret_4h": 4 / 24,
        "ret_1d": 1,
        "ret_3d": 3,
        "ret_7d": 7,
        "ret_14d": 14,
        "ret_30d": 30,
        "ret_90d": 90,
    }

    for name, days in lookbacks_days.items():
        bars = bars_fn(days)
        if n > bars and close[-1 - bars] > 0:
            features[name] = math.log(current / close[-1 - bars])
        else:
            features[name] = float("nan")

    return features
