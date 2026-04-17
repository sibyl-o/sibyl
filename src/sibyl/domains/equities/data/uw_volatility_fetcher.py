"""Fetch implied and realized volatility data from Unusual Whales.

IV vs RV spread is the foundation of volatility risk premium (VRP)
strategies.  IV rank contextualizes current vol relative to history.
Term structure slope signals contango/backwardation.

Endpoints:
    GET /stock/{ticker}/volatility/stats   — IV, RV, rank snapshot
    GET /stock/{ticker}/interpolated-iv    — IV at standard tenors
    GET /stock/{ticker}/iv-rank            — IV rank time series

Usage:
    client = UnusualWhalesClient()
    fetcher = UWVolatilityFetcher(client=client)
    data = await fetcher.fetch("AAPL")
    signals = UWVolatilityFetcher.compute_signals(data)
"""

from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWVolatilityFetcher:
    """Fetch IV/RV data from UW API."""

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> dict:
        """Fetch volatility data from multiple UW endpoints.

        Returns dict with keys: vol_stats, iv_term, iv_rank.
        """
        client = self._ensure_client()
        ticker = ticker.upper()

        vol_stats = await client.get(f"/stock/{ticker}/volatility/stats")
        iv_term = await client.get(f"/stock/{ticker}/interpolated-iv")
        iv_rank = await client.get(f"/stock/{ticker}/iv-rank")

        return {
            "vol_stats": vol_stats.get("data", {}) if vol_stats else {},
            "iv_term": iv_term.get("data", []) if iv_term else [],
            "iv_rank": iv_rank.get("data", []) if iv_rank else [],
        }

    @staticmethod
    def compute_signals(data: dict) -> dict[str, float]:
        """Compute 8 volatility features.

        Features:
            uw_iv_current: Current 30d implied volatility.
            uw_rv_current: Current 30d realized volatility.
            uw_iv_rv_spread: IV - RV (volatility risk premium).
            uw_iv_rank: IV percentile vs 1yr range (0-100).
            uw_iv_percentile: IV rank as fraction (0-1).
            uw_iv_term_slope: Slope of IV term structure (contango/backwardation).
            uw_implied_move_30d: Expected 30d move from options pricing.
            uw_vol_regime: 0=low vol, 1=mid, 2=high (from IV rank).
        """
        keys = [
            "uw_iv_current",
            "uw_rv_current",
            "uw_iv_rv_spread",
            "uw_iv_rank",
            "uw_iv_percentile",
            "uw_iv_term_slope",
            "uw_implied_move_30d",
            "uw_vol_regime",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not data:
            return out

        # --- Vol stats snapshot ---
        vs = data.get("vol_stats", {})
        if isinstance(vs, list) and vs:
            vs = vs[0]

        iv = _safe_float(vs.get("iv"))
        rv = _safe_float(vs.get("rv"))
        iv_rank = _safe_float(vs.get("iv_rank"))

        if _valid(iv):
            out["uw_iv_current"] = iv
        if _valid(rv):
            out["uw_rv_current"] = rv
        if _valid(iv) and _valid(rv):
            out["uw_iv_rv_spread"] = iv - rv
        if _valid(iv_rank):
            out["uw_iv_rank"] = iv_rank
            out["uw_iv_percentile"] = iv_rank / 100.0
            # Vol regime: low (<25), mid (25-75), high (>75)
            if iv_rank < 25:
                out["uw_vol_regime"] = 0.0
            elif iv_rank < 75:
                out["uw_vol_regime"] = 1.0
            else:
                out["uw_vol_regime"] = 2.0

        # --- IV term structure ---
        iv_term = data.get("iv_term", [])
        if isinstance(iv_term, list) and len(iv_term) >= 2:
            # Find 7d and 90d (or nearest) tenors for slope
            tenors = {}
            for entry in iv_term:
                days = entry.get("days")
                vol = _safe_float(entry.get("volatility"))
                move = _safe_float(entry.get("implied_move_perc"))
                if days is not None and _valid(vol):
                    tenors[int(days)] = vol
                # Capture 30d implied move
                if days and int(days) == 30 and _valid(move):
                    out["uw_implied_move_30d"] = move

            # Term slope: longer tenor vs shorter tenor
            short_days = min(tenors.keys()) if tenors else None
            long_days = max(tenors.keys()) if tenors else None
            if short_days and long_days and short_days != long_days:
                short_iv = tenors[short_days]
                long_iv = tenors[long_days]
                # Positive slope = contango (normal), negative = backwardation
                out["uw_iv_term_slope"] = long_iv - short_iv

            # If no 30d move found, estimate from 30d IV
            if not _valid(out["uw_implied_move_30d"]) and 30 in tenors:
                # Implied move ≈ IV * sqrt(30/365)
                out["uw_implied_move_30d"] = tenors[30] * (30 / 365) ** 0.5

        return out


def _safe_float(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _valid(val: float) -> bool:
    return not math.isnan(val)
