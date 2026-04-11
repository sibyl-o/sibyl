"""Macro feature extraction for crypto models.

Extracted from CryptoFeatureExtractor to reduce extractor.py size.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from sibyl.domains.crypto.features.utils import ensure_ts as _ensure_ts


def extract_macro_features(
    macro: dict[str, pd.DataFrame] | None,
    as_of: datetime,
) -> dict[str, float]:
    """Macro indicator features from FRED data.

    Args:
        macro: Dict mapping FRED series ID to DataFrame with timestamp/value columns.
        as_of: Point in time for feature extraction.

    Returns:
        Dict of macro feature names to values.
    """
    features: dict[str, float] = {
        "vix": float("nan"),
        "vix_change_7d": float("nan"),
        "dxy": float("nan"),
        "yield_10y": float("nan"),
        "yield_curve": float("nan"),
        "yield_curve_spread": float("nan"),
        "fed_balance_sheet_change_4w": float("nan"),
        "m2_growth_rate": float("nan"),
        "hy_spread_change_4w": float("nan"),
        "fed_funds_rate": float("nan"),
        "fed_funds_rate_change_60d": float("nan"),
    }

    if macro is None:
        return features

    def _latest(series_id: str) -> float | None:
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        as_of_ts = _ensure_ts(as_of, df["timestamp"])
        filtered = df[df["timestamp"] <= as_of_ts]
        if filtered.empty:
            return None
        return float(filtered["value"].iloc[-1])

    def _change(series_id: str, lookback: int) -> float | None:
        df = macro.get(series_id)
        if df is None or df.empty:
            return None
        as_of_ts = _ensure_ts(as_of, df["timestamp"])
        filtered = df[df["timestamp"] <= as_of_ts]
        if len(filtered) < lookback + 1:
            return None
        current = float(filtered["value"].iloc[-1])
        past = float(filtered["value"].iloc[-lookback - 1])
        return current - past

    vix = _latest("VIXCLS")
    if vix is not None:
        features["vix"] = vix
    vix_change = _change("VIXCLS", 5)  # ~5 business days = 7 calendar days
    if vix_change is not None:
        features["vix_change_7d"] = vix_change

    dxy = _latest("DTWEXBGS")
    if dxy is not None:
        features["dxy"] = dxy

    yield_10y = _latest("DGS10")
    if yield_10y is not None:
        features["yield_10y"] = yield_10y

    yield_2y = _latest("DGS2")
    if yield_10y is not None and yield_2y is not None:
        features["yield_curve"] = yield_10y - yield_2y

    # Yield curve spread: direct T10Y2Y from FRED (more accurate than DGS10-DGS2)
    yc_spread = _latest("T10Y2Y")
    if yc_spread is not None:
        features["yield_curve_spread"] = yc_spread

    # Fed balance sheet change (4-week, ~20 business days)
    fed_bs_change = _change("WALCL", 20)
    if fed_bs_change is not None:
        features["fed_balance_sheet_change_4w"] = fed_bs_change

    # M2 growth rate: YoY (52 weeks = 260 business days)
    m2_df = macro.get("M2SL")
    if m2_df is not None and not m2_df.empty:
        as_of_ts_m2 = _ensure_ts(as_of, m2_df["timestamp"])
        m2_filtered = m2_df[m2_df["timestamp"] <= as_of_ts_m2]
        # M2SL is monthly -- 52 weeks = 13 monthly observations
        if len(m2_filtered) >= 13:
            m2_latest = float(m2_filtered["value"].iloc[-1])
            m2_year_ago = float(m2_filtered["value"].iloc[-13])
            if m2_year_ago > 0:
                features["m2_growth_rate"] = (m2_latest - m2_year_ago) / m2_year_ago

    # High yield spread change (4-week, ~20 business days)
    hy_change = _change("BAMLH0A0HYM2", 20)
    if hy_change is not None:
        features["hy_spread_change_4w"] = hy_change

    # Fed funds effective rate (DFF) -- monetary policy stance
    dff = _latest("DFF")
    if dff is not None:
        features["fed_funds_rate"] = dff
    dff_change = _change("DFF", 60)  # ~60 business days = 3 months
    if dff_change is not None:
        features["fed_funds_rate_change_60d"] = dff_change

    return features
