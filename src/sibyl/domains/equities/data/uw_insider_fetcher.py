"""Fetch insider transaction data from Unusual Whales.

Insider buying/selling by officers, directors, and 10% owners is one of
the strongest cross-sectional alpha signals (Lakonishok & Lee 2001).

Endpoint: GET /insider/transactions?ticker={ticker}

Usage:
    client = UnusualWhalesClient()
    fetcher = UWInsiderFetcher(client=client)
    txns = await fetcher.fetch("AAPL")
    signals = UWInsiderFetcher.compute_signals(txns)
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWInsiderFetcher:
    """Fetch insider transactions from UW API."""

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str, *, limit: int = 100) -> list[dict]:
        """Fetch insider transactions for a ticker.

        Returns list of transaction dicts with keys: transaction_date,
        amount, price, is_director, is_officer, is_ten_percent_owner,
        filing_date, owner_name.
        """
        client = self._ensure_client()
        data = await client.get(
            "/insider/transactions",
            params={"ticker": ticker.upper(), "limit": str(limit)},
        )
        if not data:
            return []

        raw = data.get("data", [])
        if not isinstance(raw, list):
            return []

        results = []
        for entry in raw:
            results.append(
                {
                    "transaction_date": entry.get("transaction_date", ""),
                    "amount": _safe_float(entry.get("amount")),
                    "price": _safe_float(entry.get("price")),
                    "is_director": bool(entry.get("is_director")),
                    "is_officer": bool(entry.get("is_officer")),
                    "is_ten_percent_owner": bool(entry.get("is_ten_percent_owner")),
                    "filing_date": entry.get("filing_date", ""),
                    "owner_name": entry.get("owner_name", ""),
                    "sector": entry.get("sector", ""),
                }
            )
        return results

    @staticmethod
    def compute_signals(
        transactions: list[dict],
        lookback_days: int = 90,
    ) -> dict[str, float]:
        """Compute 7 insider trading features.

        Features:
            uw_insider_net_buys: Net buy count (buys - sells) in lookback.
            uw_insider_buy_value: Total dollar value of buys.
            uw_insider_sell_value: Total dollar value of sells.
            uw_insider_buy_ratio: Buys / total transactions.
            uw_insider_officer_buys: Count of officer buys (strongest signal).
            uw_insider_cluster_flag: 1.0 if 3+ insiders bought in same window.
            uw_insider_conviction: Buy value / sell value ratio.
        """
        keys = [
            "uw_insider_net_buys",
            "uw_insider_buy_value",
            "uw_insider_sell_value",
            "uw_insider_buy_ratio",
            "uw_insider_officer_buys",
            "uw_insider_cluster_flag",
            "uw_insider_conviction",
        ]
        out: dict[str, float] = {k: NAN for k in keys}

        if not transactions:
            return out

        cutoff = (datetime.now(UTC) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        recent = [t for t in transactions if t.get("transaction_date", "") >= cutoff]

        if not recent:
            return out

        buys = [t for t in recent if t["amount"] > 0]
        sells = [t for t in recent if t["amount"] < 0]

        out["uw_insider_net_buys"] = float(len(buys) - len(sells))
        out["uw_insider_buy_value"] = sum(
            t["amount"] * t["price"]
            for t in buys
            if not math.isnan(t["amount"]) and not math.isnan(t["price"])
        )
        out["uw_insider_sell_value"] = sum(
            abs(t["amount"]) * t["price"]
            for t in sells
            if not math.isnan(t["amount"]) and not math.isnan(t["price"])
        )

        total = len(buys) + len(sells)
        out["uw_insider_buy_ratio"] = len(buys) / total if total > 0 else NAN

        out["uw_insider_officer_buys"] = float(sum(1 for t in buys if t.get("is_officer")))

        # Cluster: 3+ distinct insiders buying in same lookback window
        buyer_names = set(t.get("owner_name", "") for t in buys if t.get("owner_name"))
        out["uw_insider_cluster_flag"] = 1.0 if len(buyer_names) >= 3 else 0.0

        # Conviction: buy_value / sell_value
        sell_val = out["uw_insider_sell_value"]
        buy_val = out["uw_insider_buy_value"]
        if sell_val > 0:
            out["uw_insider_conviction"] = buy_val / sell_val
        elif buy_val > 0:
            out["uw_insider_conviction"] = 10.0  # cap: all buys, no sells
        else:
            out["uw_insider_conviction"] = NAN

        return out


def _safe_float(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN
