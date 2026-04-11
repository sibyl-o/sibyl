"""Shared utility functions for crypto feature extraction sub-modules."""

from __future__ import annotations

from datetime import datetime

import pandas as pd


def ensure_ts(dt: datetime, series: pd.Series) -> pd.Timestamp:
    """Create a pd.Timestamp comparable to a Series' timezone.

    Handles timezone-aware and timezone-naive series correctly by
    localizing or removing timezone info as needed.
    """
    ts = pd.Timestamp(dt)
    series_tz = getattr(series.dt, "tz", None)
    if series_tz is not None and ts.tzinfo is None:
        ts = ts.tz_localize(series_tz)
    elif series_tz is None and ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts
