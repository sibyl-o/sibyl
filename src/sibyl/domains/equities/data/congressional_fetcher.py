"""Fetch congressional trading disclosures (STOCK Act).

Uses the House and Senate financial disclosure APIs to track
congressional stock trades.  These are public data under the
STOCK Act of 2012.

Usage:
    fetcher = CongressionalFetcher()
    trades = await fetcher.fetch_congressional_trades("AAPL", days_back=180)
    signals = CongressionalFetcher.compute_congressional_signals(trades)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

# House financial disclosure search endpoint (public).
HOUSE_FD_URL = (
    "https://house-stock-watcher-data.s3-us-west-2.amazonaws.com/data/all_transactions.json"
)


class CongressionalFetcher:
    """Fetch congressional trading disclosures from public STOCK Act data.

    Primary source: house-stock-watcher open dataset (S3-hosted JSON).
    This aggregates House financial disclosures in machine-readable format.
    """

    def __init__(self, *, timeout: float = 60.0) -> None:
        self._client = httpx.AsyncClient(timeout=timeout)
        self._cache: list[dict] | None = None

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def _load_data(self) -> list[dict]:
        """Load the full congressional trading dataset (cached)."""
        if self._cache is not None:
            return self._cache

        try:
            resp = await self._client.get(HOUSE_FD_URL)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                self._cache = data
                logger.info(
                    "Loaded %d congressional transactions from S3",
                    len(data),
                )
                return data
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Congressional data fetch failed: %s", exc)
        except Exception:
            logger.warning("Congressional data parse failed", exc_info=True)

        return []

    async def fetch_congressional_trades(
        self,
        ticker: str,
        days_back: int = 180,
    ) -> list[dict]:
        """Fetch congressional trades for a ticker.

        Args:
            ticker: Stock ticker symbol.
            days_back: How many days back to search.

        Returns:
            List of dicts with keys: date, representative, chamber,
            transaction_type, amount_range, party.
        """
        ticker = ticker.upper()
        data = await self._load_data()
        cutoff = datetime.now(UTC) - timedelta(days=days_back)

        results = []
        for entry in data:
            entry_ticker = (entry.get("ticker") or "").upper()
            # Handle dot/hyphen normalization (BRK.B vs BRK-B).
            entry_ticker_norm = entry_ticker.replace("-", ".").replace("/", ".")
            ticker_norm = ticker.replace("-", ".").replace("/", ".")

            if entry_ticker_norm != ticker_norm:
                continue

            tx_date_str = entry.get("transaction_date", "")
            if not tx_date_str:
                tx_date_str = entry.get("disclosure_date", "")
            if not tx_date_str:
                continue

            try:
                tx_date = datetime.strptime(tx_date_str, "%Y-%m-%d").replace(
                    tzinfo=UTC,
                )
            except (ValueError, TypeError):
                continue

            if tx_date < cutoff:
                continue

            tx_type = (entry.get("type") or entry.get("transaction_type") or "").lower()

            results.append(
                {
                    "date": tx_date_str,
                    "representative": entry.get("representative", ""),
                    "chamber": "house",  # This dataset is House only.
                    "transaction_type": tx_type,
                    "amount_range": entry.get("amount", ""),
                    "party": entry.get("party", ""),
                }
            )

        logger.info(
            "Found %d congressional trades for %s (last %d days)",
            len(results),
            ticker,
            days_back,
        )
        return results

    @staticmethod
    def compute_congressional_signals(trades: list[dict]) -> dict:
        """Compute aggregate congressional trading signals.

        Args:
            trades: List of trade dicts from fetch_congressional_trades().

        Returns:
            Dict with keys:
                congress_net_buys_90d: Net buy count (buys - sells) last 90d.
                congress_buyer_count: Distinct members buying.
                congress_bipartisan_flag: Both parties buying (1.0/0.0).
        """
        if not trades:
            return {
                "congress_net_buys_90d": 0,
                "congress_buyer_count": 0,
                "congress_bipartisan_flag": 0.0,
            }

        now = datetime.now(UTC)
        cutoff_90 = now - timedelta(days=90)

        buys = 0
        sells = 0
        buyer_names: set[str] = set()
        buyer_parties: set[str] = set()

        for t in trades:
            tx_date_str = t.get("date", "")
            try:
                tx_date = datetime.strptime(tx_date_str, "%Y-%m-%d").replace(
                    tzinfo=UTC,
                )
            except (ValueError, TypeError):
                continue

            if tx_date < cutoff_90:
                continue

            tx_type = t.get("transaction_type", "")
            if "purchase" in tx_type or "buy" in tx_type:
                buys += 1
                rep = t.get("representative", "")
                if rep:
                    buyer_names.add(rep)
                party = t.get("party", "")
                if party:
                    buyer_parties.add(party)
            elif "sale" in tx_type or "sell" in tx_type:
                sells += 1

        bipartisan = 1.0 if len(buyer_parties) >= 2 else 0.0

        return {
            "congress_net_buys_90d": buys - sells,
            "congress_buyer_count": len(buyer_names),
            "congress_bipartisan_flag": bipartisan,
        }
