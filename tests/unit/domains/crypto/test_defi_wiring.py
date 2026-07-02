"""Tests for defi_data prediction-context wiring + daily-cadence lookbacks.

Regression coverage for the 2026-07-01 live audit: 5 of crypto_v16b's 53
trained features were NaN at serve time while their source data existed —

(a) eth_tvl_change_7d / stablecoin_supply_change_7d /
    stablecoin_supply_zscore_30d / stablecoin_tvl_ratio, because
    ``CryptoDomainPlugin.get_prediction_context`` never included a
    ``defi_data`` key even though tvl.parquet + stablecoin_supply.parquet
    were on disk and refreshed daily, and

(b) hash_rate_change_30d, because ``_onchain_features`` scaled its
    lookback by the OHLCV bars-per-day: at the production
    ``price_interval = "1h"`` a 30-day lookback demanded >720 rows from a
    ~365-row DAILY Blockchain.com frame.

Plus the serve-time NaN-VALUE observability companion to the NAME-only
feature_schema drift guard in ``CryptoPredictionModel._predict_ml``.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.data.schema import StablecoinSupplyPoint, TVLPoint
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.data.store_loaders import load_supplementary_context
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.domains.crypto.plugin import CryptoDomainPlugin

DEFI_FEATURES = (
    "stablecoin_supply_change_7d",
    "stablecoin_supply_zscore_30d",
    "eth_tvl_change_7d",
    "stablecoin_tvl_ratio",
)


def _make_meta() -> ContractMetadata:
    expiry = datetime.now(UTC) + timedelta(days=15)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-260215-T95000",
        extra={
            "asset": "BTC",
            "strike": 95000,
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
        },
    )


def _daily_frame(n: int, col: str, base: float, *, end: datetime | None = None) -> pd.DataFrame:
    """Daily-cadence frame shaped like the live parquet loads.

    [timestamp tz-aware UTC, <col>], one row per day, mild upward drift —
    exactly the shape ``CryptoDataStore._load_df`` returns.
    """
    end = end or datetime.now(UTC)
    timestamps = pd.date_range(end=end, periods=n, freq="D", tz="UTC")
    values = base * (1.0 + 0.001 * np.arange(n))
    return pd.DataFrame({"timestamp": timestamps, col: values})


def _hourly_prices(n: int = 200, start_price: float = 95000.0) -> pd.DataFrame:
    """Synthetic hourly OHLCV — the production serve-time bar cadence."""
    rng = np.random.default_rng(7)
    end = datetime.now(UTC)
    timestamps = pd.date_range(end=end, periods=n, freq="h", tz="UTC")
    closes = start_price * np.cumprod(1 + rng.normal(0.0001, 0.005, n))
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes * (1 + rng.normal(0, 0.001, n)),
            "high": closes * (1 + abs(rng.normal(0, 0.002, n))),
            "low": closes * (1 - abs(rng.normal(0, 0.002, n))),
            "close": closes,
            "volume": rng.uniform(100, 1000, n),
        }
    )


def _seeded_store(tmp_path, n_days: int = 40) -> CryptoDataStore:
    """CryptoDataStore backed by synthetic tvl + stablecoin parquet."""
    store = CryptoDataStore(tmp_path)
    now = datetime.now(UTC)
    days = [now - timedelta(days=n_days - 1 - i) for i in range(n_days)]
    store.save_tvl([TVLPoint(timestamp=d, tvl_usd=50e9 + 1e7 * i) for i, d in enumerate(days)])
    store.save_stablecoin_supply(
        [
            StablecoinSupplyPoint(timestamp=d, total_supply_usd=150e9 + 2e7 * i)
            for i, d in enumerate(days)
        ]
    )
    return store


class TestDefiDataInPredictionContext:
    """(a) plugin wiring: defi_data reaches the prediction context."""

    def _plugin(self, store: CryptoDataStore) -> CryptoDomainPlugin:
        price_service = MagicMock()
        price_service.feature_lookback_bars.return_value = 2400
        price_service.get_prices.return_value = _hourly_prices(10)
        return CryptoDomainPlugin(price_service=price_service, data_store=store)

    def test_context_includes_defi_data(self, tmp_path):
        plugin = self._plugin(_seeded_store(tmp_path))
        ctx = plugin.get_prediction_context(_make_meta())
        assert "defi_data" in ctx
        assert set(ctx["defi_data"].keys()) == {"stablecoin_supply", "tvl"}

    def test_defi_frames_have_expected_shape(self, tmp_path):
        plugin = self._plugin(_seeded_store(tmp_path))
        defi = plugin.get_prediction_context(_make_meta())["defi_data"]
        tvl = defi["tvl"]
        supply = defi["stablecoin_supply"]
        assert list(tvl.columns) == ["timestamp", "tvl_usd"]
        assert list(supply.columns) == ["timestamp", "total_supply_usd"]
        assert len(tvl) == 40
        assert len(supply) == 40

    def test_no_store_omits_defi_data(self, tmp_path):
        price_service = MagicMock()
        price_service.feature_lookback_bars.return_value = 2400
        price_service.get_prices.return_value = _hourly_prices(10)
        plugin = CryptoDomainPlugin(price_service=price_service, data_store=None)
        ctx = plugin.get_prediction_context(_make_meta())
        assert "defi_data" not in ctx

    def test_supplementary_loader_point_in_time_filter(self, tmp_path):
        """defi_data respects end=as_of (no lookahead)."""
        store = _seeded_store(tmp_path, n_days=40)
        as_of = datetime.now(UTC) - timedelta(days=10)
        ctx = load_supplementary_context(store, "BTC", as_of)
        assert "defi_data" in ctx
        for df in ctx["defi_data"].values():
            assert (df["timestamp"] <= pd.Timestamp(as_of)).all()
            assert len(df) < 40

    def test_supplementary_loader_empty_store_omits_key(self, tmp_path):
        """Missing parquet → defi_data holds no empty frames (extractor NaN-fills)."""
        store = CryptoDataStore(tmp_path)
        ctx = load_supplementary_context(store, "BTC", datetime.now(UTC))
        assert ctx.get("defi_data", {}) == {}


class TestDefiFeaturesEndToEnd:
    """(a) extractor end-to-end: the 4 defi features are finite when the
    context carries the slice — at the PRODUCTION interval ("1h"),
    where the pre-fix bar-scaled lookbacks mis-windowed daily frames."""

    @pytest.fixture
    def defi_data(self) -> dict[str, pd.DataFrame]:
        return {
            "stablecoin_supply": _daily_frame(60, "total_supply_usd", 150e9),
            "tvl": _daily_frame(60, "tvl_usd", 50e9),
        }

    def test_all_four_finite_at_serve_interval(self, defi_data):
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _hourly_prices(200),
            _make_meta(),
            datetime.now(UTC),
            defi_data=defi_data,
        )
        for name in DEFI_FEATURES:
            assert math.isfinite(features[name]), f"{name} should be finite, got {features[name]}"

    def test_windows_are_daily_not_bar_scaled(self, defi_data):
        """7d change must span 7 daily rows, not 168 (7d of hourly bars)."""
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _hourly_prices(200),
            _make_meta(),
            datetime.now(UTC),
            defi_data=defi_data,
        )
        vals = defi_data["tvl"]["tvl_usd"].values
        expected = (vals[-1] - vals[-8]) / vals[-8]
        assert features["eth_tvl_change_7d"] == pytest.approx(expected)

    def test_nan_without_slice(self):
        """Extractor still NaN-fills when the slice is absent (tolerant path)."""
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _hourly_prices(200),
            _make_meta(),
            datetime.now(UTC),
        )
        for name in DEFI_FEATURES:
            assert math.isnan(features[name])


class TestHashRateLiveShapedFrame:
    """(b) hash_rate_change_30d on the exact live frame shape:
    ~365 daily tz-aware rows, columns [timestamp, value], interval='1h'."""

    @pytest.fixture
    def onchain_data(self) -> dict[str, pd.DataFrame]:
        return {
            "hash-rate": _daily_frame(365, "value", 7e8),
            "mempool-size": _daily_frame(365, "value", 8e7),
            "n-transactions": _daily_frame(365, "value", 4e5),
        }

    def test_hash_rate_change_30d_finite(self, onchain_data):
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _hourly_prices(200),
            _make_meta(),
            datetime.now(UTC),
            onchain_data=onchain_data,
        )
        assert math.isfinite(features["hash_rate_change_30d"])

    def test_hash_rate_window_is_30_days(self, onchain_data):
        """The lookback is 30 daily rows — not 720 hourly-scaled bars."""
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _hourly_prices(200),
            _make_meta(),
            datetime.now(UTC),
            onchain_data=onchain_data,
        )
        vals = onchain_data["hash-rate"]["value"].values
        expected = (vals[-1] - vals[-31]) / vals[-31]
        assert features["hash_rate_change_30d"] == pytest.approx(expected)

    def test_sibling_onchain_features_finite(self, onchain_data):
        """mempool/tx features share the daily-cadence fix."""
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _hourly_prices(200),
            _make_meta(),
            datetime.now(UTC),
            onchain_data=onchain_data,
        )
        assert math.isfinite(features["mempool_size_zscore_7d"])
        assert math.isfinite(features["tx_count_change_7d"])

    def test_unchanged_at_training_interval(self, onchain_data):
        """interval='1d' (training cadence) behaves as before the fix."""
        extractor = CryptoFeatureExtractor(interval="1d")
        features = extractor.extract(
            _make_daily_ohlcv(120),
            _make_meta(),
            datetime.now(UTC),
            onchain_data=onchain_data,
        )
        vals = onchain_data["hash-rate"]["value"].values
        expected = (vals[-1] - vals[-31]) / vals[-31]
        assert features["hash_rate_change_30d"] == pytest.approx(expected)


def _make_daily_ohlcv(n: int) -> pd.DataFrame:
    rng = np.random.default_rng(11)
    timestamps = pd.date_range(end=datetime.now(UTC), periods=n, freq="D", tz="UTC")
    closes = 95000.0 * np.cumprod(1 + rng.normal(0.001, 0.02, n))
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes * (1 + rng.normal(0, 0.005, n)),
            "high": closes * (1 + abs(rng.normal(0, 0.01, n))),
            "low": closes * (1 - abs(rng.normal(0, 0.01, n))),
            "close": closes,
            "volume": rng.uniform(100, 1000, n),
        }
    )


class TestNaNValueObservability:
    """Serve-time NaN-VALUE line: WARNING once per (model_dir,
    nan-feature-set) fingerprint, DEBUG thereafter; never raises."""

    LOGGER = "sibyl.domains.crypto.model"

    def _model(self) -> CryptoPredictionModel:
        return CryptoPredictionModel(model_dir="models/test_nan_obs")

    def test_fires_warning_on_nan_vector(self, caplog):
        model = self._model()
        nan = float("nan")
        X = np.array([[1.0, nan, 2.0, nan]])
        with caplog.at_level(logging.WARNING, logger=self.LOGGER):
            model._warn_nan_feature_values(X, ["a", "b", "c", "d"])
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "2/4" in msg
        assert "'b'" in msg and "'d'" in msg

    def test_dedups_to_debug_on_repeat(self, caplog):
        model = self._model()
        nan = float("nan")
        X = np.array([[1.0, nan, 2.0, nan]])
        names = ["a", "b", "c", "d"]
        with caplog.at_level(logging.DEBUG, logger=self.LOGGER):
            model._warn_nan_feature_values(X, names)
            model._warn_nan_feature_values(X, names)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert len(warnings) == 1
        assert len(debugs) == 1

    def test_new_nan_set_warns_again(self, caplog):
        model = self._model()
        nan = float("nan")
        names = ["a", "b", "c", "d"]
        with caplog.at_level(logging.WARNING, logger=self.LOGGER):
            model._warn_nan_feature_values(np.array([[1.0, nan, 2.0, 3.0]]), names)
            model._warn_nan_feature_values(np.array([[1.0, nan, 2.0, nan]]), names)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2

    def test_silent_when_no_nans(self, caplog):
        model = self._model()
        with caplog.at_level(logging.DEBUG, logger=self.LOGGER):
            model._warn_nan_feature_values(np.array([[1.0, 2.0]]), ["a", "b"])
        assert not caplog.records

    def test_never_raises_on_malformed_input(self):
        model = self._model()
        # Empty vector, mismatched names — observability must fail soft.
        model._warn_nan_feature_values(np.array([[]]), [])
        model._warn_nan_feature_values(np.array([[float("nan")]]), [])
