"""Fetch options greek exposure (GEX) data from Unusual Whales.

GEX is the single most powerful options-derived signal for equity price
direction and volatility.  Positive GEX = dealer long gamma = vol
suppression (mean reversion).  Negative GEX = dealer short gamma = vol
amplification (trending).

Endpoint: GET /stock/{ticker}/greek-exposure

Usage:
    client = UnusualWhalesClient()
    fetcher = UWGreeksFetcher(client=client)
    data = await fetcher.fetch("AAPL")
    signals = UWGreeksFetcher.compute_signals(data)
"""

from __future__ import annotations

import logging
import math

from sibyl.domains.equities.data.uw_signal_series import SignalSeries, collect_dated

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWGreeksFetcher:
    """Fetch GEX and greek exposure from UW API."""

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str) -> list[dict]:
        """Fetch greek exposure time series for a ticker.

        Returns list of daily records with call/put delta, gamma,
        vanna, charm values.
        """
        client = self._ensure_client()
        data = await client.get(f"/stock/{ticker.upper()}/greek-exposure")
        if not data:
            return []

        raw = data.get("data", [])
        if not isinstance(raw, list):
            return []

        results = []
        for entry in raw:
            results.append(
                {
                    "date": entry.get("date", ""),
                    "call_delta": _safe_float(entry.get("call_delta")),
                    "put_delta": _safe_float(entry.get("put_delta")),
                    "call_gamma": _safe_float(entry.get("call_gamma")),
                    "put_gamma": _safe_float(entry.get("put_gamma")),
                    "call_vanna": _safe_float(entry.get("call_vanna")),
                    "put_vanna": _safe_float(entry.get("put_vanna")),
                    "call_charm": _safe_float(entry.get("call_charm")),
                    "put_charm": _safe_float(entry.get("put_charm")),
                }
            )
        return results

    @staticmethod
    def compute_signal_series(records: list[dict]) -> SignalSeries:
        """Expand the dated greek series into one signal row per date.

        ``/stock/{ticker}/greek-exposure`` returns ~252 daily records, each
        carrying its own ``date``.  The lane used to collapse all of them
        into a single row stamped with *today*, so a year of history bought
        by one API call persisted as one row.  Here each record yields a
        row on its own date.

        Point-in-time by construction: the row for date *d* is
        ``compute_signals`` over the records at or before *d* only, so the
        z-score of an old row can never see a later day's gamma.

        Records whose date is missing or unparseable are dropped and
        counted — never stamped with today.
        """
        dated, dropped = collect_dated(records)
        ordered = [record for _, record in dated]

        rows: list[dict] = []
        for i, (day, _) in enumerate(dated):
            # ordered[i:] is exactly "everything at or before this date",
            # newest first — the shape compute_signals expects.
            rows.append({"date": day, **UWGreeksFetcher.compute_signals(ordered[i:])})

        return SignalSeries(rows=rows, dropped_undated=dropped)

    @staticmethod
    def compute_signals(records: list[dict]) -> dict[str, float]:
        """Compute 7 GEX-derived features from greek exposure data.

        Features:
            uw_net_gex: Net gamma exposure (call_gamma + put_gamma).
                Positive = vol suppression, negative = vol amplification.
            uw_net_delta: Net delta (call - |put|). Directional bias.
            uw_gex_zscore: Net GEX relative to recent history (20d).
            uw_vanna_exposure: Net vanna. Sensitivity of delta to vol.
            uw_charm_exposure: Net charm. Time decay of delta.
            uw_gex_sign: 1.0 if positive GEX (mean-revert regime),
                -1.0 if negative (trending regime).
            uw_delta_skew: Call delta / (|call delta| + |put delta|).
        """
        keys = [
            "uw_net_gex",
            "uw_net_delta",
            "uw_gex_zscore",
            "uw_vanna_exposure",
            "uw_charm_exposure",
            "uw_gex_sign",
            "uw_delta_skew",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not records:
            return out

        # Use most recent record for point-in-time values
        latest = records[0]  # API returns most recent first

        call_g = latest.get("call_gamma", NAN)
        put_g = latest.get("put_gamma", NAN)
        call_d = latest.get("call_delta", NAN)
        put_d = latest.get("put_delta", NAN)
        call_v = latest.get("call_vanna", NAN)
        put_v = latest.get("put_vanna", NAN)
        call_c = latest.get("call_charm", NAN)
        put_c = latest.get("put_charm", NAN)

        # Net GEX
        if _valid(call_g) and _valid(put_g):
            net_gex = call_g + put_g  # put_gamma is typically negative
            out["uw_net_gex"] = net_gex
            out["uw_gex_sign"] = 1.0 if net_gex > 0 else -1.0

        # Net delta
        if _valid(call_d) and _valid(put_d):
            out["uw_net_delta"] = call_d + put_d

            # Delta skew: proportion of call delta
            total_abs = abs(call_d) + abs(put_d)
            if total_abs > 0:
                out["uw_delta_skew"] = abs(call_d) / total_abs

        # Vanna exposure
        if _valid(call_v) and _valid(put_v):
            out["uw_vanna_exposure"] = call_v + put_v

        # Charm exposure
        if _valid(call_c) and _valid(put_c):
            out["uw_charm_exposure"] = call_c + put_c

        # GEX z-score: compare latest to recent history (exclude current)
        if len(records) >= 5:
            gex_history = []
            for r in records[1:21]:  # exclude records[0] to avoid self-contamination
                cg = r.get("call_gamma", NAN)
                pg = r.get("put_gamma", NAN)
                if _valid(cg) and _valid(pg):
                    gex_history.append(cg + pg)

            if len(gex_history) >= 5 and _valid(out["uw_net_gex"]):
                import numpy as np

                arr = np.array(gex_history)
                std = arr.std()
                if std > 0:
                    out["uw_gex_zscore"] = (out["uw_net_gex"] - arr.mean()) / std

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
