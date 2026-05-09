"""Fetch institutional-ownership concentration from Unusual Whales.

Endpoint: GET /institution/{ticker}/ownership

Different alpha source from raw insider transactions: institutional
ownership concentration (top-N share, sector-rotation flag, smart-money
shift) tends to lead 13F filing dates and shows up in cross-sectional
returns once the names are public.

Usage:
    fetcher = UWInstitutionalOwnershipFetcher()
    rows = await fetcher.fetch("AAPL")
    signals = UWInstitutionalOwnershipFetcher.compute_signals(rows)
"""

from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

NAN = float("nan")

_SMART_MONEY_TAGS: set[str] = {
    "value_investor",
    "activist",
    "hedge_fund",
}


class UWInstitutionalOwnershipFetcher:
    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str, *, limit: int = 50) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(
            f"/institution/{ticker.upper()}/ownership",
            params={"limit": str(limit)},
        )
        if not data:
            return []
        raw = data.get("data", [])
        if not isinstance(raw, list):
            return []

        results: list[dict] = []
        for entry in raw:
            tags = entry.get("tags") or []
            if not isinstance(tags, list):
                tags = []
            results.append(
                {
                    "name": entry.get("name", ""),
                    "short_name": entry.get("short_name", ""),
                    "units": _safe_int(entry.get("units")),
                    "units_change": _safe_int(entry.get("units_change")),
                    "value": _safe_float(entry.get("value")),
                    "inst_value": _safe_float(entry.get("inst_value")),
                    "inst_share_value": _safe_float(entry.get("inst_share_value")),
                    "shares_outstanding": _safe_float(entry.get("shares_outstanding")),
                    "report_date": entry.get("report_date", ""),
                    "filing_date": entry.get("filing_date", ""),
                    "first_buy": entry.get("first_buy", ""),
                    "tags": [str(t) for t in tags],
                }
            )
        return results

    @staticmethod
    def compute_signals(holders: list[dict]) -> dict[str, float]:
        """Compute 7 institutional-ownership features.

        Features:
            uw_inst_holder_count: Number of institutional holders.
            uw_inst_top10_concentration: Top-10 share of total institutional value.
            uw_inst_smart_money_share: Share held by value/activist/HF tags.
            uw_inst_net_units_change: Sum of units_change across all holders.
            uw_inst_buy_holder_ratio: Holders adding shares / total holders.
            uw_inst_total_inst_value: Total $ value of institutional positions.
            uw_inst_pct_of_float: inst_value / shares_outstanding (proxy).
        """
        keys = [
            "uw_inst_holder_count",
            "uw_inst_top10_concentration",
            "uw_inst_smart_money_share",
            "uw_inst_net_units_change",
            "uw_inst_buy_holder_ratio",
            "uw_inst_total_inst_value",
            "uw_inst_pct_of_float",
        ]
        out: dict[str, float] = {k: NAN for k in keys}
        if not holders:
            return out

        out["uw_inst_holder_count"] = float(len(holders))

        values = [h["value"] for h in holders if not math.isnan(h["value"])]
        total_val = sum(values)
        out["uw_inst_total_inst_value"] = total_val if values else NAN

        if values and total_val > 0:
            top10 = sorted(values, reverse=True)[:10]
            out["uw_inst_top10_concentration"] = sum(top10) / total_val

            smart_val = sum(
                h["value"]
                for h in holders
                if not math.isnan(h["value"])
                and any(t in _SMART_MONEY_TAGS for t in h.get("tags", []))
            )
            out["uw_inst_smart_money_share"] = smart_val / total_val

        changes = [h["units_change"] for h in holders if h["units_change"] != 0]
        if changes:
            out["uw_inst_net_units_change"] = float(sum(changes))
            out["uw_inst_buy_holder_ratio"] = float(
                sum(1 for c in changes if c > 0) / len(changes)
            )

        # Aggregate inst_value vs shares_outstanding from any holder that has both
        for h in holders:
            so = h.get("shares_outstanding", NAN)
            iv = h.get("inst_value", NAN)
            if not math.isnan(so) and so > 0 and not math.isnan(iv):
                out["uw_inst_pct_of_float"] = iv / so
                break

        return out


def _safe_float(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _safe_int(val) -> int:
    if val is None:
        return 0
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return 0
