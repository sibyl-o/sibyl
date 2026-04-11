"""Calendar feature extraction for crypto models.

Extracted from CryptoFeatureExtractor to reduce extractor.py size.
"""

from __future__ import annotations

import math
from datetime import datetime


def extract_calendar_features(as_of: datetime) -> dict[str, float]:
    """Cyclical calendar features encoded as sin transforms.

    Args:
        as_of: Point in time for feature extraction.

    Returns:
        Dict of calendar feature names to values.
    """
    hour = as_of.hour
    dow = as_of.weekday()
    month = as_of.month

    return {
        "hour_sin": math.sin(2 * math.pi * hour / 24),
        "dow_sin": math.sin(2 * math.pi * dow / 7),
        "month_sin": math.sin(2 * math.pi * (month - 1) / 12),
    }
