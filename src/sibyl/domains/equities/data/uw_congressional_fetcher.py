"""Fetch congressional trades from Unusual Whales (House + Senate).

Enhancement over the existing :class:`CongressionalFetcher` which only
covers House data via the S3 stock-watcher dataset.  UW provides:

- Both House and Senate trades (Senate has different info edge)
- Real-time availability (S3 has multi-day lag)
- Filing delay metadata (transaction_date vs disclosure_date)

Endpoint:
    GET /congress/recent-trades

Usage:
    client = UnusualWhalesClient()
    fetcher = UWCongressionalFetcher(client=client)
    trades = await fetcher.fetch_trades("AAPL")
    signals = UWCongressionalFetcher.compute_congressional_signals(trades)
"""

from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWCongressionalFetcher:
    """Fetch congressional trades from Unusual Whales.

    Existing ``congress_*`` features from S3 are preserved.  These
    ``uw_congress_*`` features coexist — the model learns which source
    is more predictive.

    Args:
        client: Shared :class:`UnusualWhalesClient`.  If *None*, a new
                one is created on first use.
    """

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch_trades(
        self,
        ticker: str | None = None,
        *,
        limit: int = 500,
    ) -> list[dict]:
        """Fetch recent congressional trades.

        Args:
            ticker: Optional ticker filter.  If *None*, fetches all
                recent trades (caller filters downstream).
            limit: Max records to return.

        Returns:
            List of normalized trade dicts with keys:
            ``date``, ``ticker``, ``representative``, ``chamber``,
            ``transaction_type``, ``amount_range``, ``party``,
            ``transaction_date``, ``disclosure_date``,
            ``filing_delay_days``.
            Empty list on error.
        """
        client = self._ensure_client()

        data = await client.get("/congress/recent-trades")
        if not data:
            return []

        raw = data.get("data", data) if isinstance(data, dict) else data
        if not isinstance(raw, list):
            logger.warning("Unexpected congressional response: %s", type(raw))
            return []

        results: list[dict] = []
        for r in raw:
            if len(results) >= limit:
                break
            try:
                trade_ticker = str(r.get("ticker", r.get("symbol", ""))).upper()
                if ticker and trade_ticker != ticker.upper():
                    continue

                txn_type = str(
                    r.get("type", r.get("txn_type", r.get("transaction_type", "")))
                ).lower()

                # Normalize transaction type
                if txn_type in ("purchase", "buy", "p"):
                    txn_type = "buy"
                elif txn_type in ("sale", "sell", "s", "sale_full", "sale_partial"):
                    txn_type = "sell"

                name = str(r.get("politician", r.get("representative", r.get("name", ""))))
                chamber = str(r.get("chamber", "")).lower()
                party = str(r.get("party", "")).upper()
                amount = str(r.get("amount", r.get("amounts", r.get("amount_range", ""))))

                # Filing delay computation
                txn_date_str = str(r.get("transaction_date", r.get("txn_date", "")))
                disc_date_str = str(r.get("disclosure_date", r.get("filing_date", "")))
                filing_delay = _compute_filing_delay(txn_date_str, disc_date_str)

                # Best date for storage
                date_str = txn_date_str or disc_date_str or ""
                if date_str:
                    try:
                        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                        date_str = dt.strftime("%Y-%m-%d")
                    except (ValueError, TypeError):
                        pass

                results.append(
                    {
                        "date": date_str,
                        "ticker": trade_ticker,
                        "representative": name,
                        "chamber": chamber,
                        "transaction_type": txn_type,
                        "amount_range": amount,
                        "party": party,
                        "transaction_date": txn_date_str,
                        "disclosure_date": disc_date_str,
                        "filing_delay_days": filing_delay,
                    }
                )
            except (ValueError, TypeError, KeyError):
                continue

        if ticker:
            logger.info("uw_congressional %s: %d trades", ticker, len(results))
        else:
            logger.info("uw_congressional: %d total trades fetched", len(results))
        return results

    @staticmethod
    def compute_congressional_signals(
        trades: list[dict],
        lookback_days: int = 90,
    ) -> dict[str, float]:
        """Compute 4 feature-ready congressional signals.

        Args:
            trades: Congressional trade records from :meth:`fetch_trades`.
            lookback_days: Window for aggregation (default 90 days).

        Returns:
            Dict with 4 ``uw_congress_*`` feature keys.
        """
        out: dict[str, float] = {
            "uw_congress_net_buys_90d": NAN,
            "uw_congress_buyer_count": NAN,
            "uw_congress_senate_buyer_count": NAN,
            "uw_congress_filing_delay_avg": NAN,
        }

        if not trades:
            return out

        # Filter trades to lookback window (UTC-aware throughout)
        cutoff = None
        if lookback_days > 0:
            from datetime import UTC, timedelta

            cutoff = datetime.now(UTC) - timedelta(days=lookback_days)

        buy_count = 0
        sell_count = 0
        buyers: set[str] = set()
        senate_buyers: set[str] = set()
        filing_delays: list[float] = []

        for t in trades:
            # Date filter
            if cutoff is not None:
                date_str = t.get("date", "")
                if date_str:
                    try:
                        dt = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
                        # Ensure aware for comparison; naive dates assumed UTC
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=UTC)
                        if dt < cutoff:
                            continue
                    except (ValueError, TypeError):
                        continue  # unparseable date — skip rather than include stale trade
            txn_type = t.get("transaction_type", "")
            name = t.get("representative", "")
            chamber = t.get("chamber", "")
            delay = t.get("filing_delay_days")

            if txn_type == "buy":
                buy_count += 1
                if name:
                    buyers.add(name)
                if chamber == "senate" and name:
                    senate_buyers.add(name)
            elif txn_type == "sell":
                sell_count += 1

            if delay is not None and delay >= 0:
                filing_delays.append(float(delay))

        out["uw_congress_net_buys_90d"] = float(buy_count - sell_count)
        out["uw_congress_buyer_count"] = float(len(buyers))
        out["uw_congress_senate_buyer_count"] = float(len(senate_buyers))

        if filing_delays:
            out["uw_congress_filing_delay_avg"] = sum(filing_delays) / len(filing_delays)

        return out

    async def close(self) -> None:
        """Close the underlying client if we created it."""
        if self._client is not None:
            await self._client.close()


# ── Helpers ──────────────────────────────────────────────────


def _compute_filing_delay(txn_date_str: str, disc_date_str: str) -> float | None:
    """Compute days between transaction and disclosure.

    Returns:
        Filing delay in days, or *None* if dates can't be parsed.
    """
    if not txn_date_str or not disc_date_str:
        return None
    try:
        txn_dt = datetime.fromisoformat(txn_date_str.replace("Z", "+00:00"))
        disc_dt = datetime.fromisoformat(disc_date_str.replace("Z", "+00:00"))
        # Strip timezone info to avoid TypeError when one is naive and
        # the other is aware (bare date "2026-03-01" vs "2026-03-15T00:00:00Z").
        txn_dt = txn_dt.replace(tzinfo=None)
        disc_dt = disc_dt.replace(tzinfo=None)
        delta = (disc_dt - txn_dt).days
        return float(max(0, delta))
    except (ValueError, TypeError):
        return None
