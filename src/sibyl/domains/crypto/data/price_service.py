"""Rolling OHLCV cache for crypto assets.

Maintains in-memory price DataFrames backed by CryptoDataStore (parquet).
Optionally refreshes from Binance via CryptoDataFetcher.

Usage:
    store = CryptoDataStore("data/crypto")
    service = CryptoPriceService(store)
    service.preload(["BTC", "ETH"])
    df = service.get_prices("BTC", lookback_bars=100)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.derivatives_fetcher import DerivativesFetcher
    from sibyl.domains.crypto.data.fear_greed_fetcher import FearGreedFetcher
    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.iv_fetcher import IVFetcher
    from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher
    from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher
    from sibyl.domains.crypto.data.schema import OptionSummary
    from sibyl.domains.crypto.data.store import CryptoDataStore

logger = logging.getLogger(__name__)

# Minimum interval between refreshes per asset (seconds), keyed by bar interval.
# Shorter bars → more frequent refreshes to pick up new candles.
_COOLDOWN_BY_INTERVAL: dict[str, int] = {
    "1h": 60,
    "4h": 300,
    "1d": 300,
    "1w": 300,
}


class CryptoPriceService:
    """Maintains rolling OHLCV windows for crypto assets.

    get_prices() returns cached DataFrames for feature extraction.
    refresh() fetches new bars from Binance and appends to the store.
    preload() loads parquet data into memory at startup.
    """

    def __init__(
        self,
        store: CryptoDataStore,
        fetcher: CryptoDataFetcher | None = None,
        interval: str = "1d",
        *,
        derivatives_fetcher: DerivativesFetcher | None = None,
        iv_fetcher: IVFetcher | None = None,
        macro_fetcher: MacroFetcher | None = None,
        fear_greed_fetcher: FearGreedFetcher | None = None,
        options_fetcher: OptionsFetcher | None = None,
    ) -> None:
        self._store = store
        self._fetcher = fetcher
        self._interval = interval
        self._cache: dict[str, pd.DataFrame] = {}
        self._last_refresh: dict[str, datetime] = {}

        # Supplementary data fetchers
        self._derivatives_fetcher = derivatives_fetcher
        self._iv_fetcher = iv_fetcher
        self._macro_fetcher = macro_fetcher
        self._fear_greed_fetcher = fear_greed_fetcher
        self._options_fetcher = options_fetcher

        # Separate caches and cooldowns for supplementary data
        self._funding_cache: dict[str, pd.DataFrame] = {}
        self._oi_cache: dict[str, pd.DataFrame] = {}
        self._iv_cache: dict[str, float | None] = {}
        self._macro_cache: dict[str, pd.DataFrame] = {}
        self._fear_greed_cache: pd.DataFrame | None = None
        self._options_summaries_cache: dict[str, list[OptionSummary]] = {}
        self._coinmetrics_cache: dict[str, dict[str, pd.DataFrame]] = {}
        self._exchange_flow_cache: dict[str, dict[str, pd.DataFrame]] = {}
        self._defi_cache: dict[str, pd.DataFrame] | None = None
        self._onchain_cache: dict[str, pd.DataFrame] | None = None

        self._last_refresh_derivatives: dict[str, datetime] = {}
        self._last_refresh_iv: dict[str, datetime] = {}
        self._last_refresh_options: dict[str, datetime] = {}
        self._last_refresh_macro: datetime | None = None
        self._last_refresh_fear_greed: datetime | None = None

    def get_prices(self, asset: str, lookback_bars: int = 100) -> pd.DataFrame:
        """Get OHLCV DataFrame for an asset.

        Returns the most recent `lookback_bars` from cache.
        Loads from parquet on first call if not preloaded.
        """
        asset = asset.upper()

        if asset not in self._cache:
            self._load_from_store(asset)

        df = self._cache.get(asset)
        if df is None or df.empty:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

        return df.tail(lookback_bars).reset_index(drop=True)

    async def refresh(self, asset: str) -> int:
        """Fetch latest bars from Binance and update store + cache.

        Returns number of new rows fetched. Respects cooldown.
        """
        asset = asset.upper()

        if self._fetcher is None:
            return 0

        # Check cooldown (interval-aware)
        now = datetime.now(UTC)
        cooldown = _COOLDOWN_BY_INTERVAL.get(self._interval, 300)
        last = self._last_refresh.get(asset)
        if last is not None:
            elapsed = (now - last).total_seconds()
            if elapsed < cooldown:
                return 0

        # Determine start time: day after last cached bar, or default
        start = None
        if asset in self._cache and not self._cache[asset].empty:
            last_ts = self._cache[asset]["timestamp"].max()
            start = last_ts.to_pydatetime()

        bars = await self._fetcher.fetch_klines(
            asset,
            self._interval,
            start=start,
        )

        if bars:
            self._store.save(asset, self._interval, bars)
            self._load_from_store(asset)  # Reload merged data
            logger.info("Refreshed %s: %d new bars", asset, len(bars))

        self._last_refresh[asset] = now
        return len(bars)

    def preload(self, assets: list[str]) -> None:
        """Load parquet data into memory cache for listed assets."""
        for asset in assets:
            asset = asset.upper()
            self._load_from_store(asset)
            n = len(self._cache.get(asset, []))
            logger.info("Preloaded %s: %d bars", asset, n)

    def _load_from_store(self, asset: str) -> None:
        """Load data from parquet store into memory cache."""
        df = self._store.load(asset, self._interval)
        if not df.empty:
            df = df.sort_values("timestamp").reset_index(drop=True)
        self._cache[asset] = df

    # ── Supplementary data access ─────────────────────────

    def get_funding_rates(
        self,
        asset: str,
        lookback_bars: int = 100,
    ) -> pd.DataFrame:
        """Get cached funding rates for an asset."""
        asset = asset.upper()
        if asset not in self._funding_cache:
            df = self._store.load_funding_rates(asset)
            self._funding_cache[asset] = df
        df = self._funding_cache.get(asset)
        if df is None or df.empty:
            return pd.DataFrame(columns=["timestamp", "rate"])
        return df.tail(lookback_bars).reset_index(drop=True)

    def get_open_interest(
        self,
        asset: str,
        lookback_bars: int = 100,
    ) -> pd.DataFrame:
        """Get cached open interest for an asset."""
        asset = asset.upper()
        if asset not in self._oi_cache:
            df = self._store.load_open_interest(asset)
            self._oi_cache[asset] = df
        df = self._oi_cache.get(asset)
        if df is None or df.empty:
            return pd.DataFrame(columns=["timestamp", "oi"])
        return df.tail(lookback_bars).reset_index(drop=True)

    def get_iv(self, asset: str) -> float | None:
        """Get latest implied volatility for an asset."""
        return self._iv_cache.get(asset.upper())

    def get_macro(self, series_id: str) -> pd.DataFrame:
        """Get cached macro series."""
        if series_id not in self._macro_cache:
            df = self._store.load_macro(series_id)
            self._macro_cache[series_id] = df
        df = self._macro_cache.get(series_id)
        if df is None or df.empty:
            return pd.DataFrame(columns=["timestamp", "value"])
        return df

    def get_fear_greed(self) -> pd.DataFrame:
        """Get cached Fear & Greed Index data."""
        if self._fear_greed_cache is None:
            self._fear_greed_cache = self._store.load_fear_greed()
        df = self._fear_greed_cache
        if df is None or df.empty:
            return pd.DataFrame(columns=["timestamp", "value", "classification"])
        return df

    def get_coinmetrics(self, asset: str) -> dict[str, pd.DataFrame]:
        """Get cached Coin Metrics on-chain metrics for an asset.

        Returns a dict {metric_name: DataFrame[timestamp, value]} covering
        the community-tier metrics fetched daily by CoinMetricsFetcher.
        Empty dict if no parquets are present.
        """
        from sibyl.domains.crypto.data.coinmetrics_fetcher import COINMETRICS_METRICS

        asset = asset.upper()
        if asset not in self._coinmetrics_cache:
            loaded: dict[str, pd.DataFrame] = {}
            for metric in COINMETRICS_METRICS:
                df = self._store.load_coinmetrics(asset, metric)
                if not df.empty:
                    loaded[metric] = df
            self._coinmetrics_cache[asset] = loaded
        return self._coinmetrics_cache[asset]

    def get_exchange_flow(self, asset: str) -> dict[str, pd.DataFrame]:
        """Get cached exchange-flow metrics for an asset.

        Returns a dict {metric_name: DataFrame[timestamp, value]} covering
        CryptoQuant exchange/miner flow metrics. May be empty when the
        free tier is locked (CryptoQuant 403 short-circuit) — extractor
        feature methods fall back to NaN defaults in that case.
        """
        from sibyl.domains.crypto.data.cryptoquant_fetcher import EXCHANGE_FLOW_METRICS

        asset = asset.upper()
        if asset not in self._exchange_flow_cache:
            loaded: dict[str, pd.DataFrame] = {}
            for metric in EXCHANGE_FLOW_METRICS:
                df = self._store.load_exchange_flow(asset, metric)
                if not df.empty:
                    loaded[metric] = df
            self._exchange_flow_cache[asset] = loaded
        return self._exchange_flow_cache[asset]

    def get_defi_data(self) -> dict[str, pd.DataFrame]:
        """Get cached DeFi Llama data (stablecoin supply + TVL).

        Returns {"stablecoin_supply": df, "tvl": df}. Empty dict if neither
        parquet is present. Keys match the extractor's defi_data contract.
        """
        if self._defi_cache is None:
            loaded: dict[str, pd.DataFrame] = {}
            supply = self._store.load_stablecoin_supply()
            if not supply.empty:
                loaded["stablecoin_supply"] = supply
            tvl = self._store.load_tvl()
            if not tvl.empty:
                loaded["tvl"] = tvl
            self._defi_cache = loaded
        return self._defi_cache

    def get_onchain(self) -> dict[str, pd.DataFrame]:
        """Get cached on-chain BTC metrics from blockchain.info.

        Returns a dict {metric_name: DataFrame[timestamp, value]} covering
        market-cap, n-transactions, hash-rate, mempool-size. BTC-only by
        source (blockchain.info is bitcoin-chain).
        """
        from sibyl.domains.crypto.data.onchain_fetcher import ONCHAIN_METRICS

        if self._onchain_cache is None:
            loaded: dict[str, pd.DataFrame] = {}
            for metric in ONCHAIN_METRICS:
                df = self._store.load_onchain(metric)
                if not df.empty:
                    loaded[metric] = df
            self._onchain_cache = loaded
        return self._onchain_cache

    async def refresh_derivatives(self, asset: str) -> None:
        """Refresh funding rates and OI from derivatives exchanges."""
        if self._derivatives_fetcher is None:
            return

        asset = asset.upper()
        now = datetime.now(UTC)
        last = self._last_refresh_derivatives.get(asset)
        if last is not None and (now - last).total_seconds() < 300:
            return

        try:
            rates = await self._derivatives_fetcher.fetch_funding_rates(asset)
            if rates:
                self._store.save_funding_rates(asset, rates)
                self._funding_cache[asset] = self._store.load_funding_rates(asset)

            oi = await self._derivatives_fetcher.fetch_open_interest(asset)
            if oi:
                self._store.save_open_interest(asset, oi)
                self._oi_cache[asset] = self._store.load_open_interest(asset)
        except Exception:
            logger.exception("Failed to refresh derivatives for %s", asset)

        self._last_refresh_derivatives[asset] = now

    async def refresh_iv(self, asset: str) -> None:
        """Refresh implied volatility from Deribit."""
        if self._iv_fetcher is None:
            return

        asset = asset.upper()
        now = datetime.now(UTC)
        last = self._last_refresh_iv.get(asset)
        if last is not None and (now - last).total_seconds() < 60:
            return

        try:
            iv = await self._iv_fetcher.fetch_current_iv(asset)
            if iv is not None:
                self._iv_cache[asset] = iv
                # Also save historical vol if available
                hist = await self._iv_fetcher.fetch_historical_vol(asset)
                if hist:
                    self._store.save_iv(asset, hist)
        except Exception:
            logger.exception("Failed to refresh IV for %s", asset)

        self._last_refresh_iv[asset] = now

    async def refresh_macro(self) -> None:
        """Refresh macro data from FRED."""
        if self._macro_fetcher is None:
            return

        now = datetime.now(UTC)
        if self._last_refresh_macro is not None:
            # FRED data updates daily — refresh at most every 6 hours
            if (now - self._last_refresh_macro).total_seconds() < 21600:
                return

        try:
            from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES

            for series_id in MACRO_SERIES:
                points = await self._macro_fetcher.fetch_series(series_id)
                if points:
                    self._store.save_macro(series_id, points)
                    self._macro_cache[series_id] = self._store.load_macro(series_id)
        except Exception:
            logger.exception("Failed to refresh macro data")

        self._last_refresh_macro = now

    async def refresh_fear_greed(self) -> None:
        """Refresh Fear & Greed data from alternative.me."""
        if self._fear_greed_fetcher is None:
            return

        now = datetime.now(UTC)
        if self._last_refresh_fear_greed is not None:
            # Daily data — refresh at most every 6 hours
            if (now - self._last_refresh_fear_greed).total_seconds() < 21600:
                return

        try:
            points = await self._fear_greed_fetcher.fetch()
            if points:
                self._store.save_fear_greed(points)
                self._fear_greed_cache = self._store.load_fear_greed()
        except Exception:
            logger.exception("Failed to refresh Fear & Greed data")

        self._last_refresh_fear_greed = now

    def get_options_summaries(self, asset: str) -> list[OptionSummary]:
        """Get cached per-strike option summaries from Deribit."""
        return self._options_summaries_cache.get(asset.upper(), [])

    def get_per_strike_chain(self, asset: str) -> pd.DataFrame:
        """Get per-strike options chain DataFrame for vol surface fitting.

        Converts cached OptionSummary objects into a DataFrame with columns:
        strike, iv, timestamp, option_type, delta, gamma, nearest_expiry.
        This format is required by CryptoFeatureExtractor._extract_vol_surface_features().
        """
        summaries = self.get_options_summaries(asset)
        if not summaries:
            return pd.DataFrame()

        rows = []
        for s in summaries:
            # Skip summaries without IV (mark_price can proxy but IV is needed for SVI)
            iv = None
            if s.underlying_price and s.underlying_price > 0 and s.mark_price > 0:
                # mark_price is in BTC for Deribit — convert to IV if not directly available
                # For now, use delta-based IV approximation or skip if no greeks
                pass

            # Deribit provides mark_iv via the greeks endpoint — we stored it
            # in the mark_price field (which is already in BTC terms).
            # The actual IV comes from implied vol calculation; skip if no delta.
            if s.delta is None:
                continue

            # Approximate IV from delta using inverse-N(d1) relationship
            # For a more accurate approach, we'd need the actual implied_vol field
            # from Deribit's ticker endpoint. For now, construct from available data.
            import math

            if s.underlying_price > 0 and s.strike > 0:
                expiry_delta = s.expiry - pd.Timestamp.now(tz="UTC")
                tte_years = max(expiry_delta.total_seconds() / 31536000, 1e-6)
                # Use Brenner-Subrahmanyam approximation: IV ≈ sqrt(2π/T) * |C/S|
                # But mark_price is in BTC, not USD — convert
                mark_usd = s.mark_price * s.underlying_price
                approx_iv = math.sqrt(2 * math.pi / tte_years) * (mark_usd / s.underlying_price)
                if 0.01 < approx_iv < 5.0:  # Sanity check
                    iv = approx_iv

            if iv is None:
                continue

            rows.append(
                {
                    "strike": s.strike,
                    "iv": iv,
                    "timestamp": s.expiry,  # Use expiry as grouping key
                    "option_type": s.option_type,
                    "delta": s.delta,
                    "gamma": s.gamma,
                    "nearest_expiry": s.expiry,
                }
            )

        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows)

    async def refresh_options_summaries(self, asset: str) -> None:
        """Refresh per-strike option summaries from Deribit.

        Fetches OptionSummary objects (per-strike IV, delta, gamma, theta)
        used by the OptionsImpliedCalculator for probability estimation.
        Cooldown: 5 minutes per asset.
        """
        if self._options_fetcher is None:
            return

        asset = asset.upper()
        now = datetime.now(UTC)
        last = self._last_refresh_options.get(asset)
        if last is not None and (now - last).total_seconds() < 300:
            return

        try:
            summaries = await self._options_fetcher.fetch_options_summary(asset)
            if summaries:
                self._options_summaries_cache[asset] = summaries
        except Exception:
            logger.exception("Failed to refresh options summaries for %s", asset)

        self._last_refresh_options[asset] = now

    def preload_supplementary(self, assets: list[str]) -> None:
        """Load supplementary data from parquet into memory caches."""
        for asset in assets:
            asset = asset.upper()
            self._funding_cache[asset] = self._store.load_funding_rates(asset)
            self._oi_cache[asset] = self._store.load_open_interest(asset)
            iv_df = self._store.load_iv(asset)
            if not iv_df.empty:
                self._iv_cache[asset] = float(iv_df["vol"].iloc[-1])
            # Warm coinmetrics + exchange-flow caches per-asset
            self.get_coinmetrics(asset)
            self.get_exchange_flow(asset)

        from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES

        for sid in MACRO_SERIES:
            self._macro_cache[sid] = self._store.load_macro(sid)

        self._fear_greed_cache = self._store.load_fear_greed()
        # Warm DeFi + on-chain caches (asset-agnostic)
        self.get_defi_data()
        self.get_onchain()

    def get_data_freshness(self) -> dict[str, float | None]:
        """Return seconds since last refresh for each data source.

        Returns dict with keys: ohlcv, derivatives, iv, macro.
        None means the source was never refreshed.
        """
        now = datetime.now(UTC)
        result: dict[str, float | None] = {}

        # OHLCV: use most recent refresh across all assets
        ohlcv_ages = [(now - ts).total_seconds() for ts in self._last_refresh.values()]
        result["ohlcv"] = min(ohlcv_ages) if ohlcv_ages else None

        # Derivatives
        deriv_ages = [(now - ts).total_seconds() for ts in self._last_refresh_derivatives.values()]
        result["derivatives"] = min(deriv_ages) if deriv_ages else None

        # IV
        iv_ages = [(now - ts).total_seconds() for ts in self._last_refresh_iv.values()]
        result["iv"] = min(iv_ages) if iv_ages else None

        # Macro
        if self._last_refresh_macro is not None:
            result["macro"] = (now - self._last_refresh_macro).total_seconds()
        else:
            result["macro"] = None

        # Fear & Greed
        if self._last_refresh_fear_greed is not None:
            result["fear_greed"] = (now - self._last_refresh_fear_greed).total_seconds()
        else:
            result["fear_greed"] = None

        # Options summaries
        opt_ages = [(now - ts).total_seconds() for ts in self._last_refresh_options.values()]
        result["options"] = min(opt_ages) if opt_ages else None

        return result

    @property
    def cached_assets(self) -> list[str]:
        """List of assets currently in cache."""
        return [a for a, df in self._cache.items() if not df.empty]
