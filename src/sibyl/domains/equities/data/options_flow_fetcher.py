"""Fetch options flow and unusual activity from an exchange client.

Uses an exchange client's ``get_options_chain()`` and
``get_options_snapshot()`` to detect unusual options activity
(put/call ratio, IV percentile, etc.).

Accepts any client with Alpaca-compatible options methods.  Falls back
to creating an AlpacaClient from env vars if no client is provided.

Usage:
    # With explicit client (e.g. AlpacaClient, or any compatible client)
    fetcher = OptionsFlowFetcher(client=alpaca_client)
    flow = await fetcher.fetch_options_flow("AAPL")

    # Legacy: auto-creates AlpacaClient from env vars
    fetcher = OptionsFlowFetcher()
    flow = await fetcher.fetch_options_flow("AAPL")
    signals = OptionsFlowFetcher.compute_options_signals(flow)
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger(__name__)


class OptionsFlowFetcher:
    """Detect unusual options activity via an exchange options chain.

    Aggregates put/call volume, implied volatility, and unusual
    volume flags across the options chain for a given underlying.

    The client must support Alpaca-compatible ``get_options_chain()``
    and ``get_options_snapshot()`` methods.  If no client is provided,
    falls back to creating an AlpacaClient from environment variables.
    """

    def __init__(
        self,
        api_key: str = "",
        secret_key: str = "",
        *,
        paper: bool = True,
        client: Any | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("ALPACA_API_KEY", "")
        self._secret_key = secret_key or os.environ.get("ALPACA_SECRET_KEY", "")
        self._paper = paper
        self._client = client

    async def _ensure_client(self):
        """Lazy-init exchange client (defaults to Alpaca if none provided)."""
        if self._client is None:
            from sibyl.exchanges.alpaca.client import AlpacaClient

            self._client = AlpacaClient(
                api_key=self._api_key,
                secret_key=self._secret_key,
                paper=self._paper,
            )

    async def close(self) -> None:
        """Close the underlying Alpaca client."""
        if self._client is not None:
            await self._client.close()

    async def fetch_options_flow(self, ticker: str) -> dict:
        """Fetch aggregated options flow for a ticker.

        Queries the options chain for near-term expirations, then
        aggregates volume, open interest, and IV across strikes.

        Args:
            ticker: Underlying stock symbol (e.g. "AAPL").

        Returns:
            Dict with keys: put_call_ratio, iv_percentile,
            unusual_volume_flag, options_volume_ratio.
            Empty dict if no options data available.
        """
        await self._ensure_client()
        assert self._client is not None
        ticker = ticker.upper()

        today = date.today()
        exp_start = today.isoformat()
        exp_end = (today + timedelta(days=60)).isoformat()

        try:
            # Fetch calls and puts.
            calls = await self._client.get_options_chain(
                ticker,
                expiration_date_gte=exp_start,
                expiration_date_lte=exp_end,
                option_type="call",
                limit=100,
            )
            puts = await self._client.get_options_chain(
                ticker,
                expiration_date_gte=exp_start,
                expiration_date_lte=exp_end,
                option_type="put",
                limit=100,
            )
        except Exception:
            logger.warning("Options chain fetch failed for %s", ticker, exc_info=True)
            return {}

        if not calls and not puts:
            return {}

        # Get snapshots for volume/OI data.
        all_symbols = []
        for c in calls:
            if hasattr(c, "symbol"):
                all_symbols.append(c.symbol)
        for p in puts:
            if hasattr(p, "symbol"):
                all_symbols.append(p.symbol)

        snapshots = {}
        if all_symbols:
            try:
                # Alpaca limits snapshot requests, batch in chunks.
                for i in range(0, len(all_symbols), 20):
                    batch = all_symbols[i : i + 20]
                    batch_snaps = await self._client.get_options_snapshot(batch)
                    snapshots.update(batch_snaps)
            except Exception:
                logger.warning("Options snapshot failed for %s", ticker, exc_info=True)

        # Aggregate.
        call_volume = 0
        put_volume = 0
        unusual_count = 0
        ivs = []

        for sym, snap in snapshots.items():
            vol = getattr(snap, "volume", 0) or 0
            oi = getattr(snap, "open_interest", 0) or 0
            iv = getattr(snap, "implied_volatility", None)

            # Determine if call or put from symbol.
            # OCC format: TICKER + YYMMDD + C/P + strike*1000
            # e.g. AAPL210618P00130000 — the P/C indicator is at
            # position len(ticker)+6 (after the 6-digit date).
            is_put = False
            if hasattr(snap, "option_type"):
                is_put = snap.option_type == "put"
            else:
                suffix = sym[len(ticker) :]
                if len(suffix) >= 7:
                    # Position 6 in suffix is the C/P indicator
                    is_put = suffix[6] == "P"
                elif "P" in suffix:
                    # Fallback for non-OCC formats
                    is_put = True

            if is_put:
                put_volume += vol
            else:
                call_volume += vol

            if iv is not None:
                ivs.append(iv)

            # Unusual: volume > 2x open interest.
            if oi > 0 and vol > 2 * oi:
                unusual_count += 1

        total_vol = call_volume + put_volume
        put_call_ratio = put_volume / call_volume if call_volume > 0 else 1.0

        # IV percentile: where current ATM IV sits in range.
        iv_percentile = 0.5
        if ivs:
            current_iv = sorted(ivs)[len(ivs) // 2]  # median IV
            iv_min = min(ivs)
            iv_max = max(ivs)
            iv_range = iv_max - iv_min
            if iv_range > 0:
                iv_percentile = (current_iv - iv_min) / iv_range

        return {
            "put_call_ratio": round(put_call_ratio, 4),
            "iv_percentile": round(iv_percentile, 4),
            "unusual_volume_flag": 1 if unusual_count > 0 else 0,
            "options_volume_ratio": total_vol,  # Raw; ratio computed in extractor.
        }

    @staticmethod
    def compute_options_signals(flow_data: dict) -> dict:
        """Compute feature-ready options signals.

        Args:
            flow_data: Dict from fetch_options_flow().

        Returns:
            Dict with feature-ready keys:
                options_put_call_ratio, options_iv_percentile,
                options_unusual_volume, options_volume_ratio.
        """
        if not flow_data:
            return {
                "options_put_call_ratio": 1.0,
                "options_iv_percentile": 0.5,
                "options_unusual_volume": 0.0,
                "options_volume_ratio": 0.0,
            }

        return {
            "options_put_call_ratio": flow_data.get("put_call_ratio", 1.0),
            "options_iv_percentile": flow_data.get("iv_percentile", 0.5),
            "options_unusual_volume": float(flow_data.get("unusual_volume_flag", 0)),
            "options_volume_ratio": float(flow_data.get("options_volume_ratio", 0)),
        }
