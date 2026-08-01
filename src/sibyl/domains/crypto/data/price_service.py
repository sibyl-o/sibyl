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

# Wall-clock seconds per bar interval — the unit the staleness assertion
# (``spot_is_stale``) measures "how old is the newest bar" against.
_INTERVAL_SECONDS: dict[str, float] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "12h": 43200,
    "1d": 86400,
    "1w": 604800,
}

# How many bar intervals the newest cached bar may lag *now* before the spot it
# implies is refused as stale. 3 is deliberately loose: a `timestamp` is a bar
# OPEN, the current bar is still forming, and an ingest can miss one cycle — but
# it is tight enough that a daily parquet can never masquerade as an hourly spot.
DEFAULT_MAX_STALE_INTERVALS = 3.0

# Number of bars per calendar day for each interval — used to size feature
# lookbacks by *time* rather than a fixed bar count (correct across cadences).
_BARS_PER_DAY: dict[str, float] = {
    "1m": 1440,
    "5m": 288,
    "15m": 96,
    "30m": 48,
    "1h": 24,
    "2h": 12,
    "4h": 6,
    "6h": 4,
    "12h": 2,
    "1d": 1,
    "1w": 1 / 7,
}

# Longest feature window (calendar days) across the crypto extractor — driven by
# ret_90d / realized_cap_change_30d / amihud_illiquidity_60d, etc. Prediction
# contexts MUST fetch at least this much history or the long-horizon features
# stay NaN and trip the feature_nan_ratio quality gate. (2026-06-02 diagnostic:
# v16b NaN was 24/53=45% BLOCKED at the 100-bar default vs 5-7/53 PASS at full
# depth — the production crypto NaN floor was purely a lookback-depth bug.)
_LONGEST_FEATURE_DAYS = 100


def _normalize_vol(v: float | None) -> float | None:
    """Reject a suspicious (percent-scale-contaminated) vol so the model falls
    back to the correct realized/default vol, rather than silently guessing.

    An annualized vol fraction > 3.0 (300%) is implausible for BTC/ETH/SOL/AVAX,
    so a value above that threshold is almost certainly percent-scale (e.g. a
    stale parquet written before the iv_fetcher /100 fix). Returning None drops
    it from the IV cache; get_iv then returns None and _predict_between /
    _predict_baseline fall through to the (correct, current) realized/default
    vol. A fraction <= 3.0 passes through unchanged. Logs a warning so the event
    is auditable and a tripwire fires if the asset universe ever legitimately
    exceeds 300% vol.
    """
    if v is None or v <= 3.0:
        return v
    logger.warning(
        "crypto IV %.4f > 3.0 (percent-scale contamination?) — dropping from IV "
        "cache; model falls back to realized/default vol",
        v,
    )
    return None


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
        # One-shot audit flag for the fetcher-less construction (see refresh()).
        self._warned_no_fetcher = False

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

    def feature_lookback_bars(self, target_days: int = _LONGEST_FEATURE_DAYS) -> int:
        """Bars needed to cover the longest feature window at this interval.

        The crypto extractor has features up to ~90 calendar days (ret_90d,
        amihud_illiquidity_60d, realized_cap_change_30d, …). Sizing the lookback
        by *time* keeps it correct across cadences — 100 days is 2400 bars at 1h
        but 28800 at 5m. Floored at 100 so it never under-fetches the old
        default. The full OHLCV frame already lives in cache, so a deeper tail()
        is near-free (only feature extraction sees the extra, vectorized, rows).
        """
        per_day = _BARS_PER_DAY.get(self._interval, 24.0)
        return max(100, int(target_days * per_day))

    async def refresh(self, asset: str) -> int:
        """Fetch latest bars from Binance and update store + cache.

        Returns the number of new rows that reached the cache. Respects the
        interval-aware cooldown.

        NO-FETCHER PATH (2026-08-01 fix). This used to be
        ``if self._fetcher is None: return 0`` on the very first line — before
        the store was ever consulted and before ``_last_refresh`` was stamped.
        That is a no-op that *reports success*: 0 is exactly what a successful
        "refreshed, nothing new" returns, so a mis-wired service (the
        ``run_crypto_rv_soak.py`` daemon constructed
        ``CryptoPriceService(CryptoDataStore())`` — no fetcher, no interval)
        replayed one startup bar for its whole lifetime while every cycle
        looked healthy.

        Fetcher-less now means "this process cannot INGEST, but an out-of-
        process ingest still reaches the cache": re-read the parquet and return
        the row delta, so a caller reading the count sees real movement. Every
        caller today uses the count only for logging
        (``execution/price_feed.py`` logs ``if n > 0``; ``market_context.py``,
        ``cli/factory.py`` and ``scripts/diagnose_paper.py`` discard it), so a
        truthful delta is strictly more informative than a constant 0 and
        breaks nothing. A one-shot WARNING additionally makes the mis-wiring
        itself auditable rather than silent.
        """
        asset = asset.upper()

        # Check cooldown (interval-aware) — applies to both paths so the
        # fetcher-less parquet re-read can't spin on every call either.
        now = datetime.now(UTC)
        cooldown = _COOLDOWN_BY_INTERVAL.get(self._interval, 300)
        last = self._last_refresh.get(asset)
        if last is not None:
            elapsed = (now - last).total_seconds()
            if elapsed < cooldown:
                return 0

        if self._fetcher is None:
            return self._reload_from_store(asset, now)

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

    def _reload_from_store(self, asset: str, now: datetime) -> int:
        """Fetcher-less refresh: re-read the parquet, return the row delta.

        Warns ONCE per service instance so a service wired without a fetcher is
        auditable at the point it is first asked to refresh (the construction
        site is often far from the decision path that depends on it).
        """
        if not self._warned_no_fetcher:
            self._warned_no_fetcher = True
            logger.warning(
                "CryptoPriceService(interval=%s) has no fetcher — refresh(%s) can only "
                "re-read the parquet store; NO new bars are ingested in this process. "
                "If this service backs a live/paper decision path, construct it with "
                "fetcher=CryptoDataFetcher().",
                self._interval,
                asset,
            )
        before = len(self._cache.get(asset, ()))
        self._load_from_store(asset)
        after = len(self._cache.get(asset, ()))
        self._last_refresh[asset] = now
        return max(0, after - before)

    # ── Staleness assertion ───────────────────────────────

    def newest_bar_age_seconds(self, asset: str, *, now: datetime | None = None) -> float | None:
        """Wall-clock age of the newest cached bar, or None if there is no data.

        Loads from the store on first touch, exactly like ``get_prices``.
        """
        df = self.get_prices(asset, lookback_bars=1)
        if df.empty or "timestamp" not in df.columns:
            return None
        try:
            ts = pd.Timestamp(df["timestamp"].iloc[-1])
        except (ValueError, TypeError):
            return None
        if ts is pd.NaT or pd.isna(ts):
            return None
        # A naive parquet timestamp is UTC by construction across this codebase.
        ts = ts.tz_localize(UTC) if ts.tzinfo is None else ts.tz_convert(UTC)
        return float(((now or datetime.now(UTC)) - ts.to_pydatetime()).total_seconds())

    def spot_is_stale(
        self,
        asset: str,
        *,
        max_intervals: float = DEFAULT_MAX_STALE_INTERVALS,
        now: datetime | None = None,
    ) -> bool:
        """True when the newest bar is too old to imply a usable spot.

        FAIL-CLOSED: no data at all is stale. Callers on a decision path should
        ABSTAIN on True rather than serve the last close — a frozen cache
        otherwise replays one price forever and every downstream statistic
        (log-return, jump z-score, realized vol) degenerates to a constant.
        """
        age = self.newest_bar_age_seconds(asset, now=now)
        if age is None:
            return True
        return age > max_intervals * _INTERVAL_SECONDS.get(self._interval, 3600.0)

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
        # IV moves slowly and each refresh triggers TWO Deribit calls per asset
        # (fetch_current_iv + fetch_historical_vol); the historical-vol parquet is
        # already re-ingested daily by systemd, so an hourly live top-up is ample.
        if last is not None and (now - last).total_seconds() < 3600:
            return

        # Stamp BEFORE the fetch — the cooldown is a LEASE, not a completion
        # marker: a second concurrent call inside the window returns instantly
        # instead of double-fetching, and a failed fetch still waits out the
        # hour (identical to the old end-of-method stamp, which was already
        # unconditional).
        self._last_refresh_iv[asset] = now

        try:
            iv = await self._iv_fetcher.fetch_current_iv(asset)
            if iv is not None:
                self._iv_cache[asset] = _normalize_vol(iv)
                # Also save historical vol if available
                hist = await self._iv_fetcher.fetch_historical_vol(asset)
                if hist:
                    self._store.save_iv(asset, hist)
        except Exception:
            logger.exception("Failed to refresh IV for %s", asset)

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
            # A row with no delta (Deribit gave neither a greeks object nor a
            # usable mark_iv to compute one from) can't anchor a smile point.
            if s.delta is None:
                continue

            # Prefer Deribit's own mark_iv (PERCENT → fraction). Only fall back to
            # the Brenner-Subrahmanyam mark-price approximation when mark_iv is
            # absent, so the surface fits on the exchange's real IV, not a proxy.
            iv: float | None = None
            if s.mark_iv is not None and s.mark_iv > 0:
                # Same sanity clamp as the fallback below — the percent-contamination
                # class (#1217) means an exchange row can carry a garbage mark_iv;
                # present-but-insane drops the row (no proxy fallback: a row whose
                # exchange IV can't be trusted shouldn't be trusted via a proxy).
                candidate = s.mark_iv / 100.0
                if 0.01 < candidate < 5.0:
                    iv = candidate
            elif s.underlying_price > 0 and s.strike > 0:
                import math

                expiry_delta = s.expiry - pd.Timestamp.now(tz="UTC")
                tte_years = max(expiry_delta.total_seconds() / (365.25 * 86400), 1e-6)
                # Brenner-Subrahmanyam: IV ≈ sqrt(2π/T) * |C/S| (mark_price is BTC)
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
        # Lease semantics (mirrors refresh_iv): stamp BEFORE fetching so a
        # concurrent fire-and-forget task within the window no-ops instead of
        # double-fetching; a failed fetch waits out the cooldown (the stamp
        # was already unconditional).
        self._last_refresh_options[asset] = now

        try:
            summaries = await self._options_fetcher.fetch_options_summary(asset)
            if summaries:
                self._options_summaries_cache[asset] = summaries
        except Exception:
            logger.exception("Failed to refresh options summaries for %s", asset)

    def preload_supplementary(self, assets: list[str]) -> None:
        """Load supplementary data from parquet into memory caches."""
        for asset in assets:
            asset = asset.upper()
            self._funding_cache[asset] = self._store.load_funding_rates(asset)
            self._oi_cache[asset] = self._store.load_open_interest(asset)
            iv_df = self._store.load_iv(asset)
            if not iv_df.empty:
                self._iv_cache[asset] = _normalize_vol(float(iv_df["vol"].iloc[-1]))

        from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES

        for sid in MACRO_SERIES:
            self._macro_cache[sid] = self._store.load_macro(sid)

        self._fear_greed_cache = self._store.load_fear_greed()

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
