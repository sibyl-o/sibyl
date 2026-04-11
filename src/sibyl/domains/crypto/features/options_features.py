"""Options-derived feature extraction for crypto models.

Extracted from CryptoFeatureExtractor to reduce extractor.py size.
Covers vega/theta, IV skew, GEX features.
"""

from __future__ import annotations

import math

import pandas as pd


def extract_options_vega_theta_features(
    options_chain: pd.DataFrame | None,
) -> dict[str, float]:
    """Vega/theta features from Deribit options chain.

    Features (2):
        net_vega: Aggregate dealer vega exposure (vol sensitivity).
        atm_theta_avg: Average ATM theta (time decay pressure).

    Returns NaN when data is unavailable.
    """
    nan = float("nan")
    features: dict[str, float] = {
        "net_vega": nan,
        "atm_theta_avg": nan,
    }

    if options_chain is None or options_chain.empty:
        return features

    latest = options_chain.iloc[-1]
    nv = latest.get("net_vega")
    if nv is not None and not (isinstance(nv, float) and math.isnan(nv)):
        features["net_vega"] = float(nv)
    at = latest.get("atm_theta_avg")
    if at is not None and not (isinstance(at, float) and math.isnan(at)):
        features["atm_theta_avg"] = float(at)

    return features


def extract_iv_skew_features(
    implied_vol: float | None,
    vol_features: dict[str, float],
    cross_asset_iv: float | None,
) -> dict[str, float]:
    """IV skew and cross-asset IV divergence features.

    Args:
        implied_vol: Current implied volatility.
        vol_features: Previously computed volatility features dict.
        cross_asset_iv: Implied vol for the paired asset.

    Returns:
        Dict of IV skew feature names to values.
    """
    features: dict[str, float] = {
        "iv_skew_25d": float("nan"),
        "btc_eth_iv_divergence": float("nan"),
        "iv_term_structure": float("nan"),
    }

    # 25-delta skew approximation
    if implied_vol is not None:
        vol_7d = vol_features.get("vol_7d")
        vol_30d = vol_features.get("vol_30d")
        if (
            vol_7d is not None
            and vol_30d is not None
            and not math.isnan(vol_7d)
            and not math.isnan(vol_30d)
            and vol_30d > 0.01
        ):
            features["iv_skew_25d"] = (implied_vol - vol_7d) / vol_30d

    # BTC/ETH IV divergence
    if implied_vol is not None and cross_asset_iv is not None:
        features["btc_eth_iv_divergence"] = implied_vol - cross_asset_iv

    # IV term structure (IV / RV90d)
    if implied_vol is not None:
        vol_90d = vol_features.get("vol_90d")
        if vol_90d is not None and not math.isnan(vol_90d) and vol_90d > 1e-10:
            features["iv_term_structure"] = implied_vol / vol_90d

    return features
