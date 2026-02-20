"""Paper price feed — updates PaperMarketClient prices from real market data.

During paper trading, contract prices need to move based on real data rather
than sitting static at 50¢. This service:

1. Fetches current spot prices from CryptoPriceService
2. Runs Black-Scholes baseline to derive implied contract prices
3. Updates PaperMarketClient mid prices accordingly

Usage:
    feed = PaperPriceFeed(paper_client, price_service, registry)
    await feed.update(contract_ids)  # Called each poll cycle
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.registry import DomainRegistry
    from sibyl.markets.paper_client import PaperMarketClient

logger = logging.getLogger(__name__)

# Default BS parameters
_DEFAULT_VOL = {"BTC": 0.65, "ETH": 0.75}
_DEFAULT_RISK_FREE = 0.045


def _normal_cdf(x: float) -> float:
    """Standard normal CDF."""
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _bs_prob(
    spot: float, strike: float, tte_years: float,
    vol: float, r: float = _DEFAULT_RISK_FREE,
) -> float:
    """Black-Scholes probability that price > strike at expiry."""
    if strike <= 0 or spot <= 0:
        return 0.5
    if tte_years <= 0:
        # Expired: return intrinsic value
        return 0.98 if spot > strike else 0.02
    d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (
        vol * math.sqrt(tte_years)
    )
    return max(0.02, min(0.98, _normal_cdf(d2)))


class PaperPriceFeed:
    """Updates PaperMarketClient prices from real crypto spot data."""

    def __init__(
        self,
        client: PaperMarketClient,
        price_service: CryptoPriceService,
        registry: DomainRegistry,
    ) -> None:
        self._client = client
        self._price_service = price_service
        self._registry = registry

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """Refresh spot data for specified assets regardless of contract list.

        Use this to bootstrap price data when no contracts exist yet.
        """
        for asset in (assets or ["BTC", "ETH"]):
            try:
                await self._price_service.refresh(asset)
            except Exception:
                logger.debug("Asset refresh failed for %s", asset, exc_info=True)

    async def update(self, contract_ids: list[str]) -> None:
        """Update paper contract prices based on current spot data.

        For each crypto contract, derive an implied price from Black-Scholes
        using real spot data and set it on the paper client.

        Refreshes spot prices from Binance before computing contract prices,
        so that probabilities move with the real market.
        """
        # Refresh spot prices for assets referenced in contract IDs.
        # Simple extraction avoids double-parsing each contract.
        refreshed: set[str] = set()
        for cid in contract_ids:
            upper = cid.upper()
            for asset in ("BTC", "ETH"):
                if asset in upper and asset not in refreshed:
                    refreshed.add(asset)
                    try:
                        n = await self._price_service.refresh(asset)
                        if n > 0:
                            logger.info(
                                "Price feed refreshed %s: %d new bars", asset, n,
                            )
                    except Exception:
                        logger.debug(
                            "Price refresh failed for %s", asset, exc_info=True,
                        )

        # Update contract prices from refreshed spot data
        for contract_id in contract_ids:
            try:
                self._update_one(contract_id)
            except Exception:
                logger.debug("Price feed skip %s", contract_id, exc_info=True)

    def _update_one(self, contract_id: str) -> None:
        """Update a single contract's paper price."""
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "crypto":
            return

        asset = metadata.extra.get("asset", "BTC")
        strike = metadata.extra.get("strike", 0)
        if strike <= 0:
            return

        # Get latest spot from price service
        prices = self._price_service.get_prices(asset, lookback_bars=1)
        if prices.empty:
            return

        spot = float(prices["close"].iloc[-1])

        # Time to expiry
        year = metadata.extra.get("expiry_year", 2026)
        month = metadata.extra.get("expiry_month", 6)
        day = metadata.extra.get("expiry_day", 15)
        try:
            expiry = datetime(year, month, day, 23, 59, 59, tzinfo=UTC)
        except ValueError:
            return

        now = datetime.now(UTC)
        tte = max(0.0, (expiry - now).total_seconds() / (86400.0 * 365.25))

        vol = _DEFAULT_VOL.get(asset, 0.65)
        prob = _bs_prob(spot, strike, tte, vol)

        contract_type = metadata.contract_type
        if contract_type == "price_below":
            prob = 1.0 - prob

        price_cents = max(1, min(99, round(prob * 100)))
        self._client.set_price(contract_id, price_cents)
