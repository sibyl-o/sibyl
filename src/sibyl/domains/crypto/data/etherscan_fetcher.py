"""Fetch ETH exchange-wallet balances from the Etherscan API.

Free-tier alternative to CryptoQuant's exchange-flow data
(``CryptoQuantFetcher`` is paywall-locked at the free tier — see the
2026-05-09 short-circuit). Etherscan's public REST API gives 5 req/s and
100K req/day for free with a registered key.

Approach: maintain a small list of known-exchange ETH hot-wallet
addresses, fetch each one's current balance, and emit one
``ExchangeFlowPoint`` per address. Downstream consumers (extractor's
``_exchange_flow_features``) compute deltas across consecutive snapshots
to derive flow signals — analogous to CryptoQuant's aggregated
``exchange_inflow`` / ``exchange_outflow`` / ``exchange_netflow``.

Scope (intentionally minimal):
  * ETH only (Etherscan is the eth-chain explorer; BTC needs a separate
    explorer like blockchain.info).
  * Top-3 exchanges by reserve at the time of writing — Binance, Coinbase,
    Kraken — covering the bulk of CEX flow signal. Easy to extend.
  * Read-only balance snapshots; no transaction-level enrichment.

Not yet wired to ingest schedule. Stand up CryptoTournament IC evidence
that on-chain flow features add edge before paying the ingest cost.

Usage::

    fetcher = EtherscanFetcher()  # reads ETHERSCAN_API_KEY from env
    points = await fetcher.fetch_all()
    # → {"binance": [ExchangeFlowPoint(...)], "coinbase": [...], ...}
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import ExchangeFlowPoint
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

ETHERSCAN_BASE = "https://api.etherscan.io/api"

# Wei → ETH conversion factor (1 ETH = 1e18 Wei). Etherscan returns
# raw Wei integers; downstream consumers want human-scale ETH values
# so deltas are interpretable in the extractor.
WEI_PER_ETH = 1e18

# Known-exchange ETH hot-wallet addresses. Sourced from Etherscan's
# public "Top Accounts" labeling (2026-05). These are the principal
# CEX deposit/withdrawal aggregators — flow into them = "inflow",
# flow out = "outflow", in CryptoQuant nomenclature.
EXCHANGE_WALLETS: dict[str, str] = {
    "binance": "0x28C6c06298d514Db089934071355E5743bf21d60",
    "coinbase": "0x71660c4005BA85c37ccec55d0C4493E66Fe775d3",
    "kraken": "0x2910543Af39abA0Cd09dBb2D50200b3E800A63D2",
}


class EtherscanFetcher:
    """Fetch ETH balances of known-exchange wallets from Etherscan.

    Each call to :meth:`fetch_all` returns one snapshot per wallet.
    Downstream rolling-window code (the extractor's exchange-flow
    feature methods) derives netflow / inflow / outflow signals by
    diffing consecutive snapshots.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout: float = 30.0,
        wallets: dict[str, str] | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("ETHERSCAN_API_KEY", "")
        self._wallets = wallets if wallets is not None else dict(EXCHANGE_WALLETS)
        self._client = httpx.AsyncClient(
            base_url=ETHERSCAN_BASE,
            timeout=timeout,
        )
        # Etherscan free tier: 5 req/s sustained, burst tolerated to ~10.
        self._limiter = RateLimiter(requests_per_second=5, burst=3)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_balance(self, address: str) -> float | None:
        """Fetch the current ETH balance of *address*.

        Returns the balance in ETH (not Wei) or ``None`` on failure.
        Etherscan's account/balance endpoint never paginates — one call
        returns the current balance regardless of history depth.
        """
        if not self._api_key:
            return None
        params = {
            "module": "account",
            "action": "balance",
            "address": address,
            "tag": "latest",
            "apikey": self._api_key,
        }
        with log_timing(logger, "etherscan_fetch", address=address[:12]):
            try:
                await self._limiter.acquire()
                resp = await self._client.get("", params=params)
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("Etherscan balance fetch failed for %s: %s", address[:12], exc)
                return None

            # Etherscan response: {"status":"1","message":"OK","result":"<wei>"}
            # status=0 means an error like rate-limit or bad address.
            if str(data.get("status", "")) != "1":
                msg = data.get("message") or data.get("result") or "unknown"
                logger.debug("Etherscan non-OK status for %s: %s", address[:12], msg)
                return None
            try:
                wei = int(data.get("result", "0"))
            except (ValueError, TypeError):
                return None
            return wei / WEI_PER_ETH

    async def fetch_all(self) -> dict[str, list[ExchangeFlowPoint]]:
        """Snapshot balances for every configured exchange wallet.

        Returns ``{exchange_name: [ExchangeFlowPoint(now, balance_eth)]}``.
        Each list is single-element by design — flow features derive from
        diffs across snapshots persisted to the parquet store.

        Logs (and skips) when no API key is configured, mirroring the
        CryptoQuant fetcher's behavior so the daily ingest doesn't spam
        the journal in dev environments.
        """
        if not self._api_key:
            logger.info(
                "ETHERSCAN_API_KEY not set — skipping Etherscan ingest. "
                "Get a free key at https://etherscan.io/apis to enable "
                "ETH exchange-wallet balance tracking."
            )
            return {name: [] for name in self._wallets}

        now = datetime.now(UTC)
        out: dict[str, list[ExchangeFlowPoint]] = {}
        for name, address in self._wallets.items():
            balance = await self.fetch_balance(address)
            if balance is None:
                out[name] = []
                continue
            out[name] = [ExchangeFlowPoint(timestamp=now, value=balance)]
            logger.info(
                "Etherscan: %s wallet balance %.2f ETH",
                name,
                balance,
            )
        return out
