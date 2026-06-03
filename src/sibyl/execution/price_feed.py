"""Paper price feeds — update PaperMarketClient prices from real market data.

During paper trading, contract prices need to move based on real data rather
than sitting static at 50¢. Each domain has a price feed that derives prices
from a simpler model than the full prediction model:

- **Crypto**: Black-Scholes from spot → full model uses XGBoost+BS+Dirichlet
- **Weather**: Raw GFS CDF (no bias correction) → full model uses bias-corrected CDF+XGBoost

This creates realistic edge: the full model sees patterns the price feed doesn't.

Usage:
    feed = PaperPriceFeed(paper_client, price_service, registry)
    await feed.update(contract_ids)  # Called each poll cycle
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.registry import DomainRegistry
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService
    from sibyl.markets.paper_client import PaperMarketClient

logger = logging.getLogger(__name__)

# Default BS parameters
_DEFAULT_VOL = {"BTC": 0.65, "ETH": 0.75}
_DEFAULT_RISK_FREE = 0.045


def _normal_cdf(x: float) -> float:
    """Standard normal CDF."""
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _bs_prob(
    spot: float,
    strike: float,
    tte_years: float,
    vol: float,
    r: float = _DEFAULT_RISK_FREE,
) -> float:
    """Black-Scholes probability that price > strike at expiry."""
    if strike <= 0 or spot <= 0:
        return 0.5
    if tte_years <= 0:
        # Expired: return intrinsic value
        return 0.98 if spot > strike else 0.02
    d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (vol * math.sqrt(tte_years))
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
        for asset in assets or ["BTC", "ETH"]:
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
                                "Price feed refreshed %s: %d new bars",
                                asset,
                                n,
                            )
                    except Exception:
                        logger.debug(
                            "Price refresh failed for %s",
                            asset,
                            exc_info=True,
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

        # Adjust probability based on contract direction.
        # "price_above" (default): prob = P(S > K) — already computed by _bs_prob.
        # "price_below": prob = P(S < K) = 1 - P(S > K).
        # Other types (e.g. "price_between") are not handled — they would
        # require two-boundary CDF computation.
        contract_type = metadata.contract_type
        if contract_type == "price_below":
            prob = 1.0 - prob

        price_cents = max(1, min(99, round(prob * 100)))
        self._client.set_price(contract_id, price_cents)


# ---------------------------------------------------------------------------
# Helpers for precipitation / snow CDFs
# ---------------------------------------------------------------------------


def _lognormal_exceedance(threshold: float, mu_ln: float, sigma_ln: float) -> float:
    """P(X > threshold) where log(X) ~ N(mu_ln, sigma_ln²)."""
    if threshold <= 0:
        return 0.99
    z = (math.log(threshold) - mu_ln) / sigma_ln
    return 1.0 - _normal_cdf(z)


# ---------------------------------------------------------------------------
# Weather paper price feed
# ---------------------------------------------------------------------------


class WeatherPaperPriceFeed:
    """Set paper contract prices from raw GFS forecast + simple CDF.

    Uses raw GFS forecast (NO bias correction, NO XGBoost) to derive
    contract probabilities.  This is the "naive market" view — a market
    participant who trusts raw NWP without corrections.

    The full WeatherPredictionModel (with bias correction + XGBoost) then
    finds edge where corrections matter, analogous to how crypto's
    PaperPriceFeed uses simple BS while the ML model uses XGBoost+BS.
    """

    # Raw GFS uncertainty (no bias correction → wider sigma)
    _RAW_SIGMA_F: float = 4.5  # Fahrenheit, typical 1-3 day GFS error
    _SNOW_SIGMA_LN: float = 0.8  # Wide log-normal σ for snowfall
    _PRECIP_SIGMA_LN: float = 0.7  # Log-normal σ for precipitation
    _WIND_SIGMA_MPH: float = 5.0  # Wind speed forecast error in mph

    def __init__(
        self,
        client: PaperMarketClient,
        forecast_service: WeatherForecastService,
        registry: DomainRegistry,
    ) -> None:
        self._client = client
        self._forecast_service = forecast_service
        self._registry = registry

    def update_prices(self, contract_ids: list[str]) -> None:
        """Update paper contract prices from raw GFS forecast."""
        for contract_id in contract_ids:
            try:
                self._update_one(contract_id)
            except Exception:
                logger.debug("Weather price feed skip %s", contract_id, exc_info=True)

    def _update_one(self, contract_id: str) -> None:
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return

        city = metadata.extra.get("city", "")
        target_date = metadata.extra.get("target_date", "")
        threshold = metadata.extra.get("threshold")
        if not city or not target_date or threshold is None:
            return

        forecast = self._forecast_service.get_forecast(city, target_date)
        if forecast is None:
            return

        prob = self._raw_probability(metadata.contract_type, float(threshold), forecast)
        if prob is None:
            return

        price_cents = max(1, min(99, round(prob * 100)))
        self._client.set_price(contract_id, price_cents)

    def _raw_probability(
        self,
        contract_type: str,
        threshold: float,
        forecast: object,
    ) -> float | None:
        """Raw CDF probability WITHOUT bias correction."""
        if contract_type == "daily_high":
            temp = getattr(forecast, "forecast_high_f", None)
            if temp is None:
                return None
            z = (temp - threshold) / self._RAW_SIGMA_F
            return _normal_cdf(z)  # P(actual > threshold)

        if contract_type == "daily_low":
            temp = getattr(forecast, "forecast_low_f", None)
            if temp is None:
                return None
            z = (temp - threshold) / self._RAW_SIGMA_F
            return _normal_cdf(z)

        if contract_type == "snowfall":
            snow = getattr(forecast, "snowfall_sum_in", None)
            if snow is None or snow <= 0:
                return 0.05 if threshold <= 0.5 else 0.02
            mu_ln = math.log(max(snow, 0.01))
            return _lognormal_exceedance(threshold, mu_ln, self._SNOW_SIGMA_LN)

        if contract_type == "precipitation":
            precip = getattr(forecast, "precip_sum_in", None)
            if precip is None or precip <= 0:
                return 0.05 if threshold <= 0.1 else 0.02
            mu_ln = math.log(max(precip, 0.01))
            return _lognormal_exceedance(threshold, mu_ln, self._PRECIP_SIGMA_LN)

        if contract_type == "wind_speed":
            wind = getattr(forecast, "wind_speed_max_mph", None)
            if wind is None:
                return None
            z = (wind - threshold) / self._WIND_SIGMA_MPH
            return _normal_cdf(z)

        return None


# ---------------------------------------------------------------------------
# Composite price feed — delegates to multiple domain feeds
# ---------------------------------------------------------------------------


class CompositePaperPriceFeed:
    """Combines multiple domain price feeds into one.

    The crypto PaperPriceFeed and WeatherPaperPriceFeed have different
    interfaces (async vs sync).  This composite normalizes both behind
    a single ``update_prices`` / ``update`` surface so the factory and
    LiveTrader can treat them uniformly.
    """

    def __init__(self, feeds: list) -> None:
        self._feeds = feeds

    def update_prices(self, contract_ids: list[str]) -> None:
        """Sync dispatch to all child feeds."""
        for feed in self._feeds:
            try:
                if hasattr(feed, "update_prices"):
                    feed.update_prices(contract_ids)
            except Exception:
                logger.debug(
                    "Composite feed: child %s failed",
                    type(feed).__name__,
                    exc_info=True,
                )

    async def update(self, contract_ids: list[str]) -> None:
        """Async dispatch — calls async feeds with await, sync feeds directly."""
        for feed in self._feeds:
            try:
                if hasattr(feed, "update"):
                    await feed.update(contract_ids)
                elif hasattr(feed, "update_prices"):
                    feed.update_prices(contract_ids)
            except Exception:
                logger.debug(
                    "Composite feed: child %s failed",
                    type(feed).__name__,
                    exc_info=True,
                )

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """Delegate refresh to feeds that support it (crypto)."""
        for feed in self._feeds:
            if hasattr(feed, "refresh_assets"):
                try:
                    await feed.refresh_assets(assets)
                except Exception:
                    logger.debug(
                        "Composite feed: refresh failed for %s",
                        type(feed).__name__,
                        exc_info=True,
                    )


# ---------------------------------------------------------------------------
# Economics base rate pricing
# ---------------------------------------------------------------------------

# Historical average probabilities for macro contract types.
# Used instead of flat 50c when no live market data is available.
ECONOMICS_BASE_RATES: dict[str, int] = {
    "KXRATECUTCOUNT": 55,  # Fed rate cut count — moderate probability in easing cycle
    "KXCPI": 52,  # CPI above/below threshold — near coin flip historically
    "KXGDP": 58,  # GDP growth — positive growth most quarters
    "KXPAYROLLS": 55,  # Payrolls above threshold — slight positive bias
}


def get_economics_init_price(contract_id: str) -> int:
    """Return a realistic initial price for an economics contract.

    Uses historical base rates for known contract types.
    Returns 50 for unknown types.
    """
    upper = contract_id.upper()
    for prefix, base_price in ECONOMICS_BASE_RATES.items():
        if upper.startswith(prefix):
            return base_price
    return 50


# ---------------------------------------------------------------------------
# Model-based initial pricing
# ---------------------------------------------------------------------------


def model_init_price(registry: DomainRegistry, contract_id: str) -> int:
    """Use the domain model to derive an initial price for a paper contract.

    Asks the registry for the model that handles this contract, then calls
    ``model.predict()`` to get a probability.  Falls back to 50 if the
    model or context is unavailable.

    Passes the domain prediction context (OHLCV prices, spot, supplementary
    feeds) exactly like the per-cycle directional path, so the model isn't
    starved at startup — without it crypto's ``_predict_ml`` saw
    ``prices=NoneType`` and logged the alarming ``$97000 hardcoded`` /
    ``no price data`` warnings once per contract at every (re)start. Cosmetic
    (the seed is overwritten by the first ``PaperPriceFeed.update``) but the
    spam made the dashboard look broken.
    """
    try:
        metadata = registry.parse_contract(contract_id)
        if metadata is None:
            return 50

        model = registry.get_model_for_contract(contract_id)
        if model is None:
            return 50

        plugin = registry.get_plugin(contract_id)
        context = plugin.get_prediction_context(metadata) if plugin else {}
        prob = model.predict(contract_id, metadata, **context)
        if prob is None:
            return 50

        return max(1, min(99, round(float(prob) * 100)))
    except Exception:
        logger.debug("model_init_price fallback for %s", contract_id, exc_info=True)
        return 50


# ---------------------------------------------------------------------------
# Kalshi price feed — real market prices for non-crypto domains
# ---------------------------------------------------------------------------


class CompositePriceFeed:
    """Combines multiple price feeds (e.g. crypto BS + Kalshi real prices)."""

    def __init__(self, *feeds: Any) -> None:
        self._feeds = feeds

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        for feed in self._feeds:
            await feed.refresh_assets(assets)

    async def update(self, contract_ids: list[str]) -> None:
        for feed in self._feeds:
            await feed.update(contract_ids)


class KalshiPriceFeed:
    """Updates PaperMarketClient prices from real Kalshi market data.

    Unlike PaperPriceFeed (crypto-only, uses BS from spot), this fetches
    actual last-trade prices from the Kalshi API for any domain (NHL, MLB,
    weather, economics). This creates realistic paper trading: the full model
    predicts probability, compares to real market prices, and only trades
    when edge exceeds the cost threshold.
    """

    def __init__(
        self,
        paper_client: PaperMarketClient,
        kalshi_client: Any,
    ) -> None:
        self._paper = paper_client
        self._kalshi = kalshi_client
        self._failures: dict[str, int] = {}

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """No-op — Kalshi contracts don't have underlying assets to refresh."""

    async def update(self, contract_ids: list[str]) -> None:
        """Fetch real prices from Kalshi and update paper client."""
        import asyncio

        for contract_id in contract_ids:
            if self._failures.get(contract_id, 0) >= 3:
                continue  # skip persistently failing contracts
            try:
                md = await self._kalshi.get_market_data(contract_id)
                price = md.last_price_cents
                if 1 <= price <= 99:
                    self._paper.set_price(contract_id, price)
                    self._failures.pop(contract_id, None)
            except Exception:
                self._failures[contract_id] = self._failures.get(contract_id, 0) + 1
                if self._failures[contract_id] <= 1:
                    logger.debug("Kalshi price fetch failed for %s", contract_id)
            # Kalshi rate limit: ~10 req/s
            await asyncio.sleep(0.12)
