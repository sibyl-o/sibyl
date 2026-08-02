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

from sibyl.domains.equities.data.uw_signal_series import (
    SignalSeries,
    collect_dated,
    parse_record_date,
)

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
    def compute_signal_series(
        transactions: list[dict],
        lookback_days: int = 90,
    ) -> SignalSeries:
        """Expand the insider transaction stream into one row per event date.

        ``/insider/transactions`` returns up to 100 dated transactions, but
        the lane used to reduce all of them to a single row stamped *today*
        holding one 90-day rolling aggregate.  Every historical training
        date therefore saw NaN.

        Here each distinct ``transaction_date`` yields a row whose features
        are the same 90-day rolling aggregate evaluated **as of that date**,
        so an old row can never see a later filing.

        Note this returns historical rows only.  The caller still writes
        the now-anchored row, which is *not* redundant for this lane: when
        the newest transaction is older than the lookback, the now-anchored
        row is the one that honestly reads "no insider activity in the last
        90 days", which a stale historical row would otherwise mask.
        """
        dated, dropped = collect_dated(transactions, date_keys=("transaction_date",))

        rows: list[dict] = []
        seen: set[str] = set()
        for day, _ in dated:  # newest first
            if day in seen:
                continue
            seen.add(day)
            rows.append(
                {
                    "date": day,
                    **UWInsiderFetcher.compute_signals(
                        transactions, lookback_days=lookback_days, as_of=day
                    ),
                }
            )

        return SignalSeries(rows=rows, dropped_undated=dropped)

    @staticmethod
    def compute_signals(
        transactions: list[dict],
        lookback_days: int = 90,
        as_of: str | None = None,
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

        Args:
            transactions: Normalized transactions from :meth:`fetch`.
            lookback_days: Rolling window width in days.
            as_of: Anchor the window at this ``YYYY-MM-DD`` date instead of
                *now*, and additionally exclude transactions dated after it
                (no lookahead).  ``None`` keeps the original now-anchored,
                upper-unbounded behaviour byte-for-byte.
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

        if as_of is None:
            # Legacy path: anchor at now, no upper bound.
            cutoff = (datetime.now(UTC) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
            recent = [t for t in transactions if t.get("transaction_date", "") >= cutoff]
        else:
            anchor = parse_record_date(as_of)
            if anchor is None:
                return out
            cutoff = (
                datetime.fromisoformat(anchor).replace(tzinfo=UTC) - timedelta(days=lookback_days)
            ).strftime("%Y-%m-%d")
            # Compare on the PARSED date: a timestamped "2026-04-01T12:00"
            # sorts after the bare "2026-04-01" as a raw string and would
            # wrongly fall outside its own as-of window.
            recent = []
            for t in transactions:
                day = parse_record_date(t.get("transaction_date"))
                if day is not None and cutoff <= day <= anchor:
                    recent.append(t)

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
