"""Fetch short interest and short volume data from Unusual Whales.

Short interest relative to float, days to cover, and daily short volume
ratio are contrarian signals for value investing: heavily shorted +
fundamental quality = potential squeeze + mean reversion.

Endpoints:
    GET /shorts/{ticker}/interest-float/v2  — SI, float, days to cover
    GET /shorts/{ticker}/volume-and-ratio    — daily short volume
    GET /shorts/{ticker}/ftds               — failures to deliver
    GET /shorts/{ticker}/data               — borrow rate/availability

Usage:
    client = UnusualWhalesClient()
    fetcher = UWShortsFetcher(client=client)
    data = await fetcher.fetch("AAPL")
    signals = UWShortsFetcher.compute_signals(data)
"""

from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWShortsFetcher:
    """Fetch short interest and volume data from UW API."""

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient
            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> dict:
        """Fetch short data from multiple UW endpoints.

        Returns dict with keys: interest, volume, ftds, borrow.
        """
        client = self._ensure_client()
        ticker = ticker.upper()

        interest = await client.get(f"/shorts/{ticker}/interest-float/v2")
        volume = await client.get(f"/shorts/{ticker}/volume-and-ratio")
        ftds = await client.get(f"/shorts/{ticker}/ftds")
        borrow = await client.get(f"/shorts/{ticker}/data")

        return {
            "interest": interest.get("data", []) if interest else [],
            "volume": volume.get("data", []) if volume else [],
            "ftds": ftds.get("data", []) if ftds else [],
            "borrow": borrow.get("data", []) if borrow else [],
        }

    @staticmethod
    def compute_signals(data: dict) -> dict[str, float]:
        """Compute 8 short-related features.

        Features:
            uw_si_float_pct: Short interest as % of float.
            uw_days_to_cover: Days to cover at avg volume.
            uw_si_change: Change in SI vs prior report.
            uw_short_vol_ratio: Daily short volume / total volume.
            uw_short_vol_zscore: Short vol ratio z-score vs 20d.
            uw_ftd_level: Recent FTD count (normalized).
            uw_borrow_rate: Current borrow fee rate.
            uw_squeeze_score: Composite: high SI + rising + hard to borrow.
        """
        keys = [
            "uw_si_float_pct",
            "uw_days_to_cover",
            "uw_si_change",
            "uw_short_vol_ratio",
            "uw_short_vol_zscore",
            "uw_ftd_level",
            "uw_borrow_rate",
            "uw_squeeze_score",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not data:
            return out

        # --- Short interest ---
        interest = data.get("interest", [])
        if isinstance(interest, list) and interest:
            latest = interest[0]
            si_float = _safe_float(latest.get("si_float"))
            dtc = _safe_float(latest.get("days_to_cover"))
            fee = _safe_float(latest.get("fee_rate"))

            if _valid(si_float):
                out["uw_si_float_pct"] = si_float * 100  # convert to percentage
            if _valid(dtc):
                out["uw_days_to_cover"] = dtc
            if _valid(fee):
                out["uw_borrow_rate"] = fee

            # SI change: latest vs prior
            if len(interest) >= 2:
                prev_si = _safe_float(interest[1].get("si_float"))
                if _valid(si_float) and _valid(prev_si) and prev_si > 0:
                    out["uw_si_change"] = (si_float - prev_si) / prev_si

        # --- Short volume ratio ---
        volume = data.get("volume", [])
        if isinstance(volume, list) and volume:
            latest_vol = volume[0]
            short_vol = _safe_float(latest_vol.get("short_volume"))
            total_vol = _safe_float(latest_vol.get("total_volume"))

            if _valid(short_vol) and _valid(total_vol) and total_vol > 0:
                ratio = short_vol / total_vol
                out["uw_short_vol_ratio"] = ratio

                # Z-score vs recent history
                if len(volume) >= 5:
                    import numpy as np
                    ratios = []
                    for v in volume[:20]:
                        sv = _safe_float(v.get("short_volume"))
                        tv = _safe_float(v.get("total_volume"))
                        if _valid(sv) and _valid(tv) and tv > 0:
                            ratios.append(sv / tv)
                    if len(ratios) >= 5:
                        arr = np.array(ratios)
                        std = arr.std()
                        if std > 0:
                            out["uw_short_vol_zscore"] = (ratio - arr.mean()) / std

        # --- Failures to deliver ---
        ftds = data.get("ftds", [])
        if isinstance(ftds, list) and ftds:
            latest_ftd = ftds[0]
            ftd_count = _safe_float(latest_ftd.get("ftd_count",
                                    latest_ftd.get("quantity",
                                    latest_ftd.get("ftds"))))
            if _valid(ftd_count):
                out["uw_ftd_level"] = ftd_count

        # --- Squeeze score (composite) ---
        si = out["uw_si_float_pct"]
        dtc = out["uw_days_to_cover"]
        si_chg = out["uw_si_change"]
        fee = out["uw_borrow_rate"]

        score = 0.0
        n_valid = 0
        if _valid(si):
            # High SI contributes to squeeze potential
            score += min(si / 10.0, 3.0)  # cap at 30% SI contribution
            n_valid += 1
        if _valid(dtc):
            score += min(dtc / 5.0, 2.0)  # cap at 10 days
            n_valid += 1
        if _valid(si_chg) and si_chg > 0:
            score += min(si_chg * 5.0, 1.5)  # rising SI
            n_valid += 1
        if _valid(fee) and fee > 1.0:
            score += min(fee / 10.0, 1.5)  # high borrow cost
            n_valid += 1

        if n_valid >= 2:
            out["uw_squeeze_score"] = score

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
