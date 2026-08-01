"""Tests for CryptoPriceService — rolling OHLCV cache."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES
from sibyl.domains.crypto.data.price_service import CryptoPriceService
from sibyl.domains.crypto.data.schema import OptionSummary, PriceBar

pytestmark = pytest.mark.anyio


def _make_store(data: pd.DataFrame | None = None) -> MagicMock:
    """Create a mock CryptoDataStore."""
    store = MagicMock()
    if data is not None:
        store.load.return_value = data
    else:
        store.load.return_value = pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"]
        )
    store.save.return_value = 100
    return store


def _make_ohlcv(n: int = 50) -> pd.DataFrame:
    """Create sample OHLCV DataFrame with n rows."""
    dates = pd.date_range("2025-01-01", periods=n, freq="D", tz=UTC)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": [95000.0 + i * 100 for i in range(n)],
            "high": [96000.0 + i * 100 for i in range(n)],
            "low": [94000.0 + i * 100 for i in range(n)],
            "close": [95500.0 + i * 100 for i in range(n)],
            "volume": [1000.0] * n,
        }
    )


class TestGetPrices:
    def test_loads_from_store_on_first_call(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("BTC")
        assert len(result) == 50
        store.load.assert_called_once_with("BTC", "1d")

    def test_returns_tail_of_lookback(self):
        data = _make_ohlcv(200)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("BTC", lookback_bars=100)
        assert len(result) == 100
        # Should be the last 100 bars
        assert result["close"].iloc[-1] == data["close"].iloc[-1]

    def test_returns_all_when_fewer_than_lookback(self):
        data = _make_ohlcv(30)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("BTC", lookback_bars=100)
        assert len(result) == 30

    def test_empty_when_no_data(self):
        store = _make_store()  # Empty DataFrame
        service = CryptoPriceService(store)

        result = service.get_prices("BTC")
        assert result.empty

    def test_caches_between_calls(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        service.get_prices("BTC")
        service.get_prices("BTC")
        # Should only load once from store
        assert store.load.call_count == 1

    def test_case_insensitive_asset(self):
        data = _make_ohlcv(10)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("btc")
        assert len(result) == 10
        store.load.assert_called_once_with("BTC", "1d")


class TestFeatureLookbackBars:
    """Sizing the feature lookback by time keeps long-horizon features populated
    across cadences — the 100-bar default was the production NaN-floor bug."""

    def test_hourly_covers_90d_features(self):
        # 100 days * 24 bars/day = 2400 — enough for ret_90d at 1h.
        service = CryptoPriceService(_make_store(), interval="1h")
        assert service.feature_lookback_bars() == 2400

    def test_five_minute_scales_up(self):
        # Same 100 days is far more bars at a finer cadence.
        service = CryptoPriceService(_make_store(), interval="5m")
        assert service.feature_lookback_bars() == 28800

    def test_daily_floored_at_old_default(self):
        # 100 days at 1d = 100 bars; never under-fetches the legacy default.
        service = CryptoPriceService(_make_store(), interval="1d")
        assert service.feature_lookback_bars() == 100

    def test_unknown_interval_falls_back_to_hourly(self):
        service = CryptoPriceService(_make_store(), interval="3h")
        assert service.feature_lookback_bars() == 2400  # default 24 bars/day

    def test_custom_target_days(self):
        service = CryptoPriceService(_make_store(), interval="1h")
        assert service.feature_lookback_bars(target_days=30) == 720


class TestPreload:
    def test_loads_multiple_assets(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        service.preload(["BTC", "ETH"])
        assert store.load.call_count == 2
        assert "BTC" in service.cached_assets
        assert "ETH" in service.cached_assets

    def test_subsequent_get_prices_uses_cache(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        service.preload(["BTC"])
        service.get_prices("BTC")
        # Only one load total (from preload)
        assert store.load.call_count == 1


class TestRefresh:
    async def test_fetches_and_saves(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = [
            PriceBar(
                timestamp=datetime(2026, 2, 15, tzinfo=UTC),
                open=100000.0,
                high=101000.0,
                low=99000.0,
                close=100500.0,
                volume=2000.0,
            ),
        ]

        service = CryptoPriceService(store, fetcher=fetcher)
        service.preload(["BTC"])

        count = await service.refresh("BTC")
        assert count == 1
        store.save.assert_called_once()
        fetcher.fetch_klines.assert_called_once()

    async def test_respects_cooldown(self):
        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher)

        await service.refresh("BTC")
        await service.refresh("BTC")  # Should be skipped
        assert fetcher.fetch_klines.call_count == 1

    async def test_no_fetcher_never_calls_a_fetcher(self):
        """Without a fetcher nothing is fetched; an empty store yields 0 new
        rows. (The non-empty case is TestFetcherlessRefreshIsHonest — a
        fetcher-less refresh now re-reads the parquet instead of no-oping.)"""
        store = _make_store()
        service = CryptoPriceService(store, fetcher=None)

        count = await service.refresh("BTC")
        assert count == 0


class TestIntervalCooldown:
    """Verify cooldown scales with bar interval."""

    def test_1h_interval_uses_60s_cooldown(self):
        from sibyl.domains.crypto.data.price_service import _COOLDOWN_BY_INTERVAL

        assert _COOLDOWN_BY_INTERVAL["1h"] == 60

    def test_1d_interval_uses_300s_cooldown(self):
        from sibyl.domains.crypto.data.price_service import _COOLDOWN_BY_INTERVAL

        assert _COOLDOWN_BY_INTERVAL["1d"] == 300

    async def test_1h_refresh_allowed_after_61s(self):
        """With 1h interval (60s cooldown), refresh should succeed after 61s."""
        from datetime import timedelta

        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher, interval="1h")

        await service.refresh("BTC")  # First call — always succeeds
        assert fetcher.fetch_klines.call_count == 1

        # Simulate 61s elapsed (past 1h cooldown of 60s)
        service._last_refresh["BTC"] = datetime.now(UTC) - timedelta(seconds=61)
        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 2

    async def test_1d_refresh_blocked_after_61s(self):
        """With 1d interval (300s cooldown), refresh should be blocked after only 61s."""
        from datetime import timedelta

        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher, interval="1d")

        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1

        # Simulate 61s elapsed (under 1d cooldown of 300s)
        service._last_refresh["BTC"] = datetime.now(UTC) - timedelta(seconds=61)
        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1  # Still blocked

    async def test_unknown_interval_defaults_to_300s(self):
        """Unknown intervals should fall back to 300s cooldown."""
        from datetime import timedelta

        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher, interval="2h")

        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1

        # 61s later — should still be blocked (300s default)
        service._last_refresh["BTC"] = datetime.now(UTC) - timedelta(seconds=61)
        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1


class TestCachedAssets:
    def test_empty_initially(self):
        store = _make_store()
        service = CryptoPriceService(store)
        assert service.cached_assets == []

    def test_populated_after_preload(self):
        store = _make_store(_make_ohlcv(10))
        service = CryptoPriceService(store)
        service.preload(["BTC"])
        assert "BTC" in service.cached_assets


# ── Supplementary data access ──────────────────────────


class TestGetFundingRates:
    def test_returns_from_store(self):
        store = _make_store(_make_ohlcv(10))
        funding_df = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=5, freq="8h", tz=UTC),
                "rate": [0.0001, 0.0002, -0.0001, 0.0003, 0.0001],
            }
        )
        store.load_funding_rates = MagicMock(return_value=funding_df)

        service = CryptoPriceService(store)
        result = service.get_funding_rates("BTC", lookback_bars=3)
        assert len(result) == 3
        store.load_funding_rates.assert_called_once_with("BTC")

    def test_empty_when_no_data(self):
        store = _make_store()
        store.load_funding_rates = MagicMock(
            return_value=pd.DataFrame(columns=["timestamp", "rate"]),
        )
        service = CryptoPriceService(store)
        result = service.get_funding_rates("BTC")
        assert result.empty


class TestGetIV:
    def test_returns_cached_iv(self):
        store = _make_store()
        service = CryptoPriceService(store)
        service._iv_cache["BTC"] = 0.65
        assert service.get_iv("BTC") == pytest.approx(0.65)

    def test_returns_none_when_no_data(self):
        store = _make_store()
        service = CryptoPriceService(store)
        assert service.get_iv("BTC") is None


class TestNormalizeVol:
    """Defensive load-boundary rejection — a percent-scale vol (e.g. from stale
    parquet written before the iv_fetcher percent/100 fix) must be DROPPED
    rather than re-scaled, so the model falls back to realized/default vol
    instead of trusting a guessed rescale."""

    def test_percent_scale_rejected(self):
        from sibyl.domains.crypto.data.price_service import _normalize_vol

        assert _normalize_vol(59.43) is None

    def test_fraction_scale_unchanged(self):
        from sibyl.domains.crypto.data.price_service import _normalize_vol

        assert _normalize_vol(0.65) == pytest.approx(0.65)

    def test_none_passthrough(self):
        from sibyl.domains.crypto.data.price_service import _normalize_vol

        assert _normalize_vol(None) is None

    def test_boundary_at_3_unchanged(self):
        from sibyl.domains.crypto.data.price_service import _normalize_vol

        assert _normalize_vol(3.0) == pytest.approx(3.0)

    def test_just_above_boundary_rejected(self):
        from sibyl.domains.crypto.data.price_service import _normalize_vol

        assert _normalize_vol(3.01) is None


class TestPreloadSupplementaryNormalizesVol:
    """preload_supplementary populates _iv_cache from parquet — a stale
    percent-scale 'vol' column must be dropped (None) rather than land in
    cache re-scaled, so get_iv() falls through to realized/default vol."""

    def test_percent_scale_parquet_rejected(self):
        store = _make_store(_make_ohlcv(10))
        store.load_iv = MagicMock(
            return_value=pd.DataFrame(
                {
                    "timestamp": [datetime(2025, 1, 1, tzinfo=UTC)],
                    "vol": [59.43],
                }
            ),
        )

        service = CryptoPriceService(store)
        service.preload_supplementary(["BTC"])
        assert service.get_iv("BTC") is None

    def test_fraction_scale_parquet_unchanged(self):
        store = _make_store(_make_ohlcv(10))
        store.load_iv = MagicMock(
            return_value=pd.DataFrame(
                {
                    "timestamp": [datetime(2025, 1, 1, tzinfo=UTC)],
                    "vol": [0.65],
                }
            ),
        )

        service = CryptoPriceService(store)
        service.preload_supplementary(["BTC"])
        assert service.get_iv("BTC") == pytest.approx(0.65)


class TestRefreshIVNormalizesVol:
    """refresh_iv populates _iv_cache from the live fetcher — defensively
    normalized too, though fetch_current_iv already returns a fraction."""

    async def test_current_iv_already_fraction_unchanged(self):
        store = _make_store(_make_ohlcv(10))
        iv_fetcher = AsyncMock()
        iv_fetcher.fetch_current_iv.return_value = 0.65
        iv_fetcher.fetch_historical_vol.return_value = []

        service = CryptoPriceService(store, iv_fetcher=iv_fetcher)
        await service.refresh_iv("BTC")
        assert service.get_iv("BTC") == pytest.approx(0.65)


class TestRefreshIVCooldown:
    """refresh_iv is now wired into the live loop (PaperPriceFeed.update) and
    fires TWO Deribit calls per asset, so its per-asset cooldown was raised
    60s → 3600s (hourly): IV moves slowly and the historical-vol parquet is
    re-ingested daily by systemd, so an every-minute live top-up was wasteful."""

    def _iv_service(self) -> CryptoPriceService:
        store = _make_store(_make_ohlcv(10))
        iv_fetcher = AsyncMock()
        iv_fetcher.fetch_current_iv.return_value = 0.65
        iv_fetcher.fetch_historical_vol.return_value = []
        return CryptoPriceService(store, iv_fetcher=iv_fetcher)

    async def test_second_call_within_hour_is_skipped(self):
        service = self._iv_service()

        await service.refresh_iv("BTC")
        await service.refresh_iv("BTC")  # within the 3600s cooldown → skipped
        assert service._iv_fetcher.fetch_current_iv.call_count == 1

    async def test_still_blocked_just_under_an_hour(self):
        from datetime import timedelta

        service = self._iv_service()
        await service.refresh_iv("BTC")

        # 3599s elapsed — still inside the hourly cooldown.
        service._last_refresh_iv["BTC"] = datetime.now(UTC) - timedelta(seconds=3599)
        await service.refresh_iv("BTC")
        assert service._iv_fetcher.fetch_current_iv.call_count == 1

    async def test_call_after_hour_fires_again(self):
        from datetime import timedelta

        service = self._iv_service()
        await service.refresh_iv("BTC")
        assert service._iv_fetcher.fetch_current_iv.call_count == 1

        # >3600s elapsed — the cooldown has expired, so a fresh fetch fires.
        service._last_refresh_iv["BTC"] = datetime.now(UTC) - timedelta(seconds=3601)
        await service.refresh_iv("BTC")
        assert service._iv_fetcher.fetch_current_iv.call_count == 2

    async def test_concurrent_calls_fetch_once(self):
        """The cooldown stamp is a LEASE (written before the fetch, not after):
        two concurrent refresh_iv calls for the same asset must hit the
        underlying fetcher exactly ONCE — the second sees the lease and no-ops
        while the first is still in flight."""
        import asyncio

        service = self._iv_service()

        async def slow_fetch(asset: str) -> float:
            await asyncio.sleep(0.05)
            return 0.65

        service._iv_fetcher.fetch_current_iv = AsyncMock(side_effect=slow_fetch)

        await asyncio.gather(service.refresh_iv("BTC"), service.refresh_iv("BTC"))
        assert service._iv_fetcher.fetch_current_iv.call_count == 1


class TestRefreshOptionsSummariesLease:
    """refresh_options_summaries is now wired live (its cache had NO other
    producer), so its 5-min cooldown must be a lease like refresh_iv's —
    stamped before the fetch so concurrent fire-and-forget tasks no-op."""

    def _service(self) -> CryptoPriceService:
        store = _make_store(_make_ohlcv(10))
        options_fetcher = AsyncMock()
        options_fetcher.fetch_options_summary.return_value = []
        return CryptoPriceService(store, options_fetcher=options_fetcher)

    async def test_second_call_within_cooldown_is_skipped(self):
        service = self._service()

        await service.refresh_options_summaries("BTC")
        await service.refresh_options_summaries("BTC")  # within 300s → skipped
        assert service._options_fetcher.fetch_options_summary.call_count == 1

    async def test_concurrent_calls_fetch_once(self):
        """Lease semantics: two concurrent calls hit the fetcher exactly once."""
        import asyncio

        service = self._service()

        async def slow_fetch(asset: str) -> list:
            await asyncio.sleep(0.05)
            return []

        service._options_fetcher.fetch_options_summary = AsyncMock(side_effect=slow_fetch)

        await asyncio.gather(
            service.refresh_options_summaries("BTC"),
            service.refresh_options_summaries("BTC"),
        )
        assert service._options_fetcher.fetch_options_summary.call_count == 1


class TestGetPerStrikeChain:
    """get_per_strike_chain converts cached OptionSummary rows into the DataFrame
    the SVI/eSSVI surface fit consumes. With Deribit's book-summary endpoint (no
    greeks object) delta is now computed locally from mark_iv, so rows survive the
    `delta is None` drop and the chain prefers the real mark_iv over the legacy
    Brenner-Subrahmanyam mark-price proxy."""

    def _summary(
        self,
        *,
        strike: float = 100000.0,
        option_type: str = "call",
        delta: float | None = 0.42,
        mark_iv: float | None = 65.0,
        mark_price: float = 0.05,
        underlying_price: float = 95000.0,
    ) -> OptionSummary:
        return OptionSummary(
            instrument_name=f"BTC-28FEB27-{int(strike)}-{'C' if option_type == 'call' else 'P'}",
            strike=strike,
            expiry=datetime(2027, 2, 28, tzinfo=UTC),
            option_type=option_type,
            open_interest=100.0,
            volume_24h=10.0,
            mark_price=mark_price,
            underlying_price=underlying_price,
            delta=delta,
            gamma=0.00001,
            vega=0.15,
            theta=-0.02,
            mark_iv=mark_iv,
        )

    def test_uses_mark_iv_over_reconstruction(self):
        store = _make_store()
        service = CryptoPriceService(store)
        service._options_summaries_cache["BTC"] = [self._summary(mark_iv=65.0)]

        df = service.get_per_strike_chain("BTC")

        assert not df.empty
        # iv column reflects the REAL mark_iv/100, not the Brenner-Subrahmanyam
        # value (which for mark_price=0.05 would be ~0.16, nowhere near 0.65).
        assert df["iv"].iloc[0] == pytest.approx(0.65)
        assert set(df.columns) == {
            "strike",
            "iv",
            "timestamp",
            "option_type",
            "delta",
            "gamma",
            "nearest_expiry",
        }

    def test_falls_back_to_reconstruction_without_mark_iv(self):
        store = _make_store()
        service = CryptoPriceService(store)
        # delta present (e.g. from a real greeks object) but no mark_iv → the
        # Brenner-Subrahmanyam proxy still yields a usable IV, not 0.65.
        service._options_summaries_cache["BTC"] = [self._summary(mark_iv=None)]

        df = service.get_per_strike_chain("BTC")

        assert not df.empty
        assert df["iv"].iloc[0] != pytest.approx(0.65)

    def test_row_without_delta_is_dropped(self):
        store = _make_store()
        service = CryptoPriceService(store)
        # Neither greeks nor mark_iv → delta stays None → dropped (unchanged).
        service._options_summaries_cache["BTC"] = [self._summary(delta=None, mark_iv=None)]

        df = service.get_per_strike_chain("BTC")
        assert df.empty

    def test_insane_mark_iv_drops_row(self):
        """mark_iv=650.0 → 6.5 after /100 — above the 5.0 ceiling (the
        percent-contamination class, #1217). The row must be DROPPED, not
        silently re-approximated via Brenner-Subrahmanyam (this summary's
        mark_price WOULD yield an in-range proxy IV, so a surviving row would
        prove an illegal fallback)."""
        store = _make_store()
        service = CryptoPriceService(store)
        service._options_summaries_cache["BTC"] = [self._summary(mark_iv=650.0)]

        df = service.get_per_strike_chain("BTC")
        assert df.empty

    def test_below_floor_mark_iv_drops_row(self):
        """mark_iv=0.5 → 0.005 after /100 — below the 0.01 floor → dropped."""
        store = _make_store()
        service = CryptoPriceService(store)
        service._options_summaries_cache["BTC"] = [self._summary(mark_iv=0.5)]

        df = service.get_per_strike_chain("BTC")
        assert df.empty

    def test_empty_cache_returns_empty_frame(self):
        store = _make_store()
        service = CryptoPriceService(store)
        assert service.get_per_strike_chain("BTC").empty


class TestRefreshDerivatives:
    async def test_fetches_and_stores_funding(self):
        from sibyl.domains.crypto.data.schema import FundingRate

        store = _make_store(_make_ohlcv(10))
        store.save_funding_rates = MagicMock(return_value=2)
        store.load_funding_rates = MagicMock(
            return_value=pd.DataFrame(
                {"timestamp": [datetime(2025, 1, 1, tzinfo=UTC)], "rate": [0.0001]},
            ),
        )
        store.save_open_interest = MagicMock(return_value=0)
        store.load_open_interest = MagicMock(
            return_value=pd.DataFrame(columns=["timestamp", "oi"]),
        )

        deriv_fetcher = AsyncMock()
        deriv_fetcher.fetch_funding_rates.return_value = [
            FundingRate(datetime(2025, 1, 1, tzinfo=UTC), 0.0001),
        ]
        deriv_fetcher.fetch_open_interest.return_value = []

        service = CryptoPriceService(
            store,
            derivatives_fetcher=deriv_fetcher,
        )
        await service.refresh_derivatives("BTC")
        store.save_funding_rates.assert_called_once()


class TestRefreshMacro:
    async def test_fetches_macro_series(self):
        from sibyl.domains.crypto.data.schema import MacroPoint

        store = _make_store(_make_ohlcv(10))
        store.save_macro = MagicMock(return_value=1)
        store.load_macro = MagicMock(
            return_value=pd.DataFrame(
                {"timestamp": [datetime(2025, 1, 1, tzinfo=UTC)], "value": [13.5]},
            ),
        )

        macro_fetcher = AsyncMock()
        macro_fetcher.fetch_series.return_value = [
            MacroPoint(datetime(2025, 1, 1, tzinfo=UTC), 13.5),
        ]

        service = CryptoPriceService(
            store,
            macro_fetcher=macro_fetcher,
        )
        await service.refresh_macro()
        assert macro_fetcher.fetch_series.call_count == len(MACRO_SERIES)


# ── Data freshness ────────────────────────────────────────


class TestGetDataFreshness:
    def test_returns_none_when_never_refreshed(self):
        """All sources return None when never refreshed."""
        store = _make_store()
        service = CryptoPriceService(store)

        freshness = service.get_data_freshness()
        assert freshness["ohlcv"] is None
        assert freshness["derivatives"] is None
        assert freshness["iv"] is None
        assert freshness["macro"] is None

    async def test_returns_seconds_when_refreshed(self):
        """OHLCV freshness returns seconds since last refresh."""
        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher)
        await service.refresh("BTC")

        freshness = service.get_data_freshness()
        assert freshness["ohlcv"] is not None
        assert isinstance(freshness["ohlcv"], float)
        # Should be very recent (less than 5 seconds)
        assert freshness["ohlcv"] < 5.0


# ── Fetcher-less refresh honesty (the frozen-spot defect) ──


def _hourly_ohlcv(n: int = 60, *, end: datetime | None = None) -> pd.DataFrame:
    """Hourly OHLCV whose LAST bar timestamp is ``end`` (default: now)."""
    end = end or datetime.now(UTC)
    dates = pd.date_range(end=pd.Timestamp(end), periods=n, freq="h", tz=UTC)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": [95000.0 + i for i in range(n)],
            "high": [96000.0 + i for i in range(n)],
            "low": [94000.0 + i for i in range(n)],
            "close": [95500.0 + i for i in range(n)],
            "volume": [1000.0] * n,
        }
    )


class TestFetcherlessRefreshIsHonest:
    """A fetcher-less ``refresh()`` used to short-circuit to ``return 0`` on its
    FIRST line — never touching the store, never stamping ``_last_refresh``.
    A caller could not distinguish that no-op from "refreshed, nothing new",
    and an out-of-process parquet ingest never reached the in-memory cache
    (the run_crypto_rv_soak.py frozen-spot defect: one daily bar replayed for
    the daemon's whole lifetime)."""

    async def test_reload_picks_up_rows_written_out_of_process(self):
        store = _make_store(_make_ohlcv(10))
        service = CryptoPriceService(store, fetcher=None)
        service.preload(["BTC"])
        assert len(service.get_prices("BTC", lookback_bars=1000)) == 10

        # An out-of-process ingest appends 2 bars to the parquet.
        store.load.return_value = _make_ohlcv(12)

        n = await service.refresh("BTC")

        assert n == 2, "refresh() must report the rows the store gained"
        assert len(service.get_prices("BTC", lookback_bars=1000)) == 12

    async def test_empty_store_still_reports_zero(self):
        """No fetcher AND nothing in the store is an honest 0."""
        store = _make_store()
        service = CryptoPriceService(store, fetcher=None)

        assert await service.refresh("BTC") == 0

    async def test_stamps_last_refresh_so_freshness_is_not_permanently_none(self):
        store = _make_store(_make_ohlcv(10))
        service = CryptoPriceService(store, fetcher=None)

        await service.refresh("BTC")

        assert service.get_data_freshness()["ohlcv"] is not None

    async def test_warns_once_that_no_fetcher_is_wired(self, caplog):
        import logging as _logging

        store = _make_store(_make_ohlcv(10))
        service = CryptoPriceService(store, fetcher=None, interval="1h")

        with caplog.at_level(_logging.WARNING, logger="sibyl.domains.crypto.data.price_service"):
            await service.refresh("BTC")
            service._last_refresh.clear()  # defeat the cooldown, force a 2nd real pass
            await service.refresh("BTC")

        warnings = [r for r in caplog.records if r.levelno >= _logging.WARNING]
        assert len(warnings) == 1, "the no-fetcher warning must fire exactly once per service"
        assert "no fetcher" in warnings[0].getMessage().lower()


class TestSpotStaleness:
    """A price service can only serve a spot as fresh as its newest bar. The
    soak priced HOURLY Kalshi brackets off a 1d parquet's trailing partial
    bar for days — a staleness assertion makes that abstain instead."""

    def test_fresh_bar_is_not_stale(self):
        store = _make_store(_hourly_ohlcv(60))
        service = CryptoPriceService(store, interval="1h")

        assert service.spot_is_stale("BTC") is False

    def test_bar_older_than_max_intervals_is_stale(self):
        end = datetime.now(UTC) - timedelta(hours=6)
        store = _make_store(_hourly_ohlcv(60, end=end))
        service = CryptoPriceService(store, interval="1h")

        assert service.spot_is_stale("BTC") is True

    def test_no_data_is_stale_fail_closed(self):
        store = _make_store()
        service = CryptoPriceService(store, interval="1h")

        assert service.spot_is_stale("BTC") is True
        assert service.newest_bar_age_seconds("BTC") is None

    def test_age_reflects_newest_bar(self):
        end = datetime.now(UTC) - timedelta(hours=2)
        store = _make_store(_hourly_ohlcv(60, end=end))
        service = CryptoPriceService(store, interval="1h")

        age = service.newest_bar_age_seconds("BTC")
        assert age is not None
        assert 7100 < age < 7300  # ~2h

    def test_daily_parquet_serving_hourly_brackets_is_stale(self):
        """The exact production defect: a 1d-interval service whose trailing
        bar is a mid-day partial, asked to be fresh at HOURLY tolerance."""
        end = datetime.now(UTC) - timedelta(hours=20)
        store = _make_store(_hourly_ohlcv(60, end=end))
        service = CryptoPriceService(store, interval="1h")

        assert service.spot_is_stale("BTC") is True
