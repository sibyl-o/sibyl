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

import asyncio
import logging
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.expiry import time_to_expiry_days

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


def _bs_survival(spot: float, strike: float, tte_years: float, vol: float, r: float) -> float:
    """Unclamped Black-Scholes P(S_T > strike). Callers validate the inputs."""
    d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte_years) / (vol * math.sqrt(tte_years))
    return _normal_cdf(d2)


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
    return max(0.02, min(0.98, _bs_survival(spot, strike, tte_years, vol, r)))


def _bs_band_prob(
    spot: float,
    floor: float,
    cap: float,
    tte_years: float,
    vol: float,
    r: float = _DEFAULT_RISK_FREE,
) -> float | None:
    """Black-Scholes probability that floor <= price <= cap at expiry.

    A Kalshi ``between`` bracket settles YES iff the settlement value lands
    INSIDE its band, so its price is the band's mass,
    ``P(S > floor) - P(S > cap)`` — not the survival value at the ticker
    label. The label is the band's midpoint, and P(S > midpoint) of a narrow
    band straddling spot is ~0.5 while the band's mass is ~0.02 (#2300: 49c
    posted against a true 2c on ``KXBTC-26AUG2909-B69750``).

    Clamped ONCE on the mass rather than per term: subtracting two survivals
    that were each clamped to [0.02, 0.98] shaves a band whose floor is deep
    in the money (P(S > floor) -> 1.0, clamped to 0.98) by up to 2c.

    ``None`` when the arguments do not describe a band — a non-positive bound
    or ``floor >= cap`` — so the caller posts nothing rather than a number for
    an event it cannot describe.
    """
    if spot <= 0 or floor <= 0 or cap <= 0 or floor >= cap:
        return None
    if tte_years <= 0:
        # Expired: intrinsic, mirroring _bs_prob's 0.98 / 0.02.
        return 0.98 if floor <= spot <= cap else 0.02
    mass = _bs_survival(spot, floor, tte_years, vol, r) - _bs_survival(spot, cap, tte_years, vol, r)
    return max(0.02, min(0.98, mass))


def _as_bound(value: object) -> float | None:
    """A venue bound (``floor_strike`` / ``cap_strike``) as a float, else None."""
    if value is None:
        return None
    try:
        bound = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return bound if math.isfinite(bound) else None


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
        # Retained references to in-flight fire-and-forget supplementary
        # (IV + options-summaries) refresh tasks — without a strong reference
        # asyncio may GC a running task mid-flight.
        self._iv_tasks: set[asyncio.Task[None]] = set()

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """Refresh spot data for specified assets regardless of contract list.

        Use this to bootstrap price data when no contracts exist yet.
        """
        # Each refresher guarded independently (mirrors the live
        # _refresh_supplementary_safe path) so an IV failure at startup
        # doesn't skip the options-summaries seed, and vice versa.
        for asset in assets or ["BTC", "ETH"]:
            try:
                await self._price_service.refresh(asset)
            except Exception:
                logger.debug("Asset refresh failed for %s", asset, exc_info=True)
            try:
                await self._price_service.refresh_iv(asset)
            except Exception:
                logger.debug("Bootstrap IV refresh failed for %s", asset, exc_info=True)
            try:
                await self._price_service.refresh_options_summaries(asset)
            except Exception:
                logger.debug(
                    "Bootstrap options-summaries refresh failed for %s", asset, exc_info=True
                )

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

        # Live supplementary top-up per refreshed asset: implied vol AND
        # per-strike options summaries. Without these the crypto _iv_cache is
        # populated ONCE at startup (from the daily parquet via
        # preload_supplementary) and the _options_summaries_cache NEVER (its
        # only producer is this call) — so every SVI/eSSVI surface + IV
        # feature runs on stale vol and the per-strike chain / options-implied
        # priors are empty. Fired as fire-and-forget tasks so a slow Deribit
        # call can NEVER stall the trading cycle. Both refreshers' cooldowns
        # are leases (stamped before the fetch), so concurrent tasks no-op; a
        # failure inside the task never touches the cycle.
        for asset in refreshed:
            task = asyncio.create_task(self._refresh_supplementary_safe(asset))
            self._iv_tasks.add(task)
            task.add_done_callback(self._iv_tasks.discard)

        # Update contract prices from refreshed spot data
        for contract_id in contract_ids:
            try:
                self._update_one(contract_id)
            except Exception:
                logger.debug("Price feed skip %s", contract_id, exc_info=True)

    async def _refresh_supplementary_safe(self, asset: str) -> None:
        """Refresh IV + options summaries, swallowing failures — detached task.

        Each refresher is guarded independently so an IV failure never skips
        the options-summaries refresh (and vice versa).
        """
        try:
            await self._price_service.refresh_iv(asset)
        except Exception:
            logger.debug("live IV refresh failed for %s", asset, exc_info=True)
        try:
            await self._price_service.refresh_options_summaries(asset)
        except Exception:
            logger.debug("live options-summaries refresh failed for %s", asset, exc_info=True)

    def _update_one(self, contract_id: str) -> None:
        """Update a single contract's paper price."""
        # Real-quote precedence (quote-fix): a contract carrying a kalshi_live
        # quote (scan harvest / public sweep) must NOT be displaced by this
        # synthetic BS-from-spot price. set_price is also protected client-side;
        # skipping here avoids the wasted parse+BS work and the debug-log noise.
        qq = getattr(self._client, "quote_quality", None)
        if qq is not None:
            info = qq(contract_id)
            if info is not None and info.get("source") == "kalshi_live":
                return
        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "crypto":
            return

        asset = metadata.extra.get("asset", "BTC")

        # Get latest spot from price service
        prices = self._price_service.get_prices(asset, lookback_bars=1)
        if prices.empty:
            return

        spot = float(prices["close"].iloc[-1])

        # Time to expiry, from the one crypto expiry contract
        # (domains/crypto/expiry.py). This used to rebuild the expiry as
        # 23:59:59 on the UTC expiry day and discard the ET hour the parser had
        # already resolved, so a Kalshi hourly crypto contract was priced at a
        # horizon of up to a full day: a synthetic quote pushed toward 50c, and
        # an edge measured against a price the real market never showed.
        tte_days = time_to_expiry_days(metadata.extra, datetime.now(UTC))
        if tte_days is None:
            return
        tte = tte_days / 365.25

        vol = _DEFAULT_VOL.get(asset, 0.65)

        # Price the event the venue settles. contract_type is the venue's own
        # strike_type as mapped by CryptoContractParser.parse_from_market, the
        # only path that may assign one (#2283):
        #   price_above   (greater)  P(S > strike)
        #   price_below   (less)     P(S < strike) = 1 - P(S > strike)
        #   price_between (between)  P(floor <= S <= cap) from the bounds the
        #                            parser carries in extra["floor"/"cap"].
        #                            extra["strike"] is the ticker LABEL — the
        #                            band's midpoint — and is not a bound.
        # Any other type (UNVERIFIED_GEOMETRY, "generic", one added later)
        # names no settlement event this feed can price, so it posts NOTHING.
        # Until #2300 everything that was not price_below fell through to
        # P(S > strike): a between straddling spot posted ~49c against a true
        # ~2c, on 98.8% of the crypto ledger.
        contract_type = metadata.contract_type
        if contract_type == "price_between":
            floor = _as_bound(metadata.extra.get("floor"))
            cap = _as_bound(metadata.extra.get("cap"))
            if floor is None or cap is None:
                logger.debug("Price feed refuses %s: between bracket missing a bound", contract_id)
                return
            prob = _bs_band_prob(spot, floor, cap, tte, vol)
            if prob is None:
                logger.debug(
                    "Price feed refuses %s: floor %s / cap %s is not a band",
                    contract_id,
                    floor,
                    cap,
                )
                return
        elif contract_type in ("price_above", "price_below"):
            strike = metadata.extra.get("strike", 0)
            if strike <= 0:
                return
            prob = _bs_prob(spot, strike, tte, vol)
            if contract_type == "price_below":
                prob = 1.0 - prob
        else:
            return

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
        metadata = registry.parse_contract(contract_id, require_healthy=True)
        if metadata is None:
            return 50

        model = registry.get_model_for_contract(contract_id, require_healthy=True)
        if model is None:
            return 50

        plugin = registry.get_plugin(contract_id, require_healthy=True)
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


def _futures_root(contract_id: str) -> str | None:
    """Strip a futures contract's trailing month-code + 2-digit year.

    ``NGN26`` → ``NG``, ``MESM26`` → ``MES``, ``6EU26`` → ``6E``. Returns None for
    anything that doesn't end in ``<letter><2-digits>`` (e.g. a Kalshi id), so a
    misrouted non-futures contract is skipped rather than mispriced.
    """
    if len(contract_id) >= 3 and contract_id[-3].isalpha() and contract_id[-2:].isdigit():
        return contract_id[:-3]
    return None


class FuturesPriceFeed:
    """Prices futures paper contracts from the continuous-settle parquet.

    The futures TSMOM books trade real-dollar CME contracts (NG ~322¢, ES ~754950¢),
    which the 50¢ binary default and the KalshiPriceFeed (Kalshi lists no futures)
    cannot price — so the books froze: every order rested forever against a degenerate
    50¢ book and nothing filled. Each cycle this feed, for every root present in the
    active contracts, resolves the current front-month (the same FuturesContractRegistry
    the TSMOM strategy uses) and registers-or-updates that contract in the paper client
    as ``real_dollar`` at the latest ``adjusted_settle_cents`` from
    ``data/futures/<ROOT>_continuous.parquet``.

    Fixes both failure modes at once: the degenerate 50¢ price AND the stale static
    config contract (the config pins ``VXM26`` but the strategy emits the rolled
    front-month ``VXN26``), self-maintaining across monthly/quarterly rolls.
    """

    def __init__(
        self,
        paper_client: PaperMarketClient,
        *,
        registry: Any = None,
        parquet_dir: str = "data/futures",
        half_spread_cents: int = 0,
        as_of: date | None = None,
    ) -> None:
        from sibyl.markets.futures_registry import FuturesContractRegistry

        self._paper = paper_client
        self._registry = registry or FuturesContractRegistry()
        self._parquet_dir = Path(parquet_dir)
        self._half_spread = half_spread_cents
        self._as_of = as_of  # test override; None → today
        self._registered: set[str] = set()
        self._warned: set[str] = set()  # debounce: one WARNING per (kind, root)

    def _warn_once(self, key: str, msg: str, *args: Any) -> None:
        # A frozen futures book that emits nothing is the exact bug #26 retires, so a
        # root that can't price must be observable — but only once per process, not
        # every poll cycle.
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(msg, *args)

    async def refresh_assets(self, assets: list[str] | None = None) -> None:
        """No-op — futures prices come from the parquet, not an asset feed."""

    async def update(self, contract_ids: list[str]) -> None:
        """Register/update the front-month (and any held contract) at the real settle."""
        settle: dict[str, int | None] = {}

        def latest(root: str | None) -> int | None:
            if not root:
                return None
            if root not in settle:
                settle[root] = self._read_settle(root)
            return settle[root]

        roots = {r for cid in contract_ids if (r := _futures_root(cid))}
        handled: set[str] = set()
        # 1. The CURRENT front-month of each active root — this is what the strategy
        #    actually trades, so registering it fixes the stale-config "not registered".
        for root in sorted(roots):
            cid = self._front_month_contract(root)
            price = latest(root)
            if cid is not None and price is not None:
                self._apply(cid, price)
                handled.add(cid)
        # 2. Any other passed contract (e.g. an open position in a rolled-off month)
        #    so its mark-to-market stays real.
        for cid in contract_ids:
            if cid in handled:
                continue
            price = latest(_futures_root(cid))
            if price is not None:
                self._apply(cid, price)

    def _front_month_contract(self, root: str) -> str | None:
        try:
            inst = self._registry.front_month(root, as_of=self._today())
            return f"{root}{inst.contract_month}"
        except Exception:
            # Unknown root (specs not synced) or no active contract — a fixable
            # deploy-host misconfig that would otherwise re-freeze the book silently.
            self._warn_once(
                f"front:{root}",
                "futures front-month resolution failed for %s — contract not "
                "registered real_dollar; this root's paper book stays frozen",
                root,
            )
            return None

    def _today(self) -> date:
        return self._as_of if self._as_of is not None else datetime.now(UTC).date()

    def _read_settle(self, root: str) -> int | None:
        path = self._parquet_dir / f"{root}_continuous.parquet"
        if not path.is_file():
            # cleanup_models has been known to wipe data/futures/*.parquet — surface
            # the missing settle rather than letting the book re-freeze silently.
            self._warn_once(
                f"settle:{root}",
                "futures settle parquet missing for %s (%s) — book stays at 50¢",
                root,
                path,
            )
            return None
        try:
            import pandas as pd

            df = pd.read_parquet(path, columns=["adjusted_settle_cents"])
            if df.empty:
                self._warn_once(f"settle:{root}", "futures settle parquet empty for %s", root)
                return None
            val = int(df["adjusted_settle_cents"].iloc[-1])
            if val <= 0:
                self._warn_once(
                    f"settle:{root}", "futures settle non-positive for %s: %d", root, val
                )
                return None
            return val
        except Exception:
            self._warn_once(f"settle:{root}", "futures settle read failed for %s", root)
            logger.warning("futures settle read failed for %s", root, exc_info=True)
            return None

    def _apply(self, contract_id: str, price_cents: int) -> None:
        # Decide register-vs-update off the client's ACTUAL state, not an in-process
        # set: if the contract is unregistered OR registered as binary (e.g. the 50¢
        # LiveTrader refresh seed re-wrote our real_dollar market), (re)register it
        # real_dollar so set_price can't silently clamp the real price to 99¢.
        if self._paper.is_real_dollar(contract_id):
            self._paper.set_price(contract_id, price_cents)
        else:
            self._paper.register_contract(
                contract_id,
                mid_price_cents=price_cents,
                real_dollar=True,
                half_spread_cents=self._half_spread,
                domain="futures",
            )
            self._registered.add(contract_id)
