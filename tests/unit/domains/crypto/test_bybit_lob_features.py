"""Unit tests for the Bybit perp LOB feature family (S5b).

Covers the standalone family extractor, the schema-drift guard on its
feature names, and the wiring through CryptoFeatureExtractor.extract().
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.bybit_lob import (
    FEATURE_NAMES,
    extract_bybit_lob_features,
)
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.markets.base import OrderBook, OrderBookLevel

# Schema-drift guard: these names are persisted in trained-model
# features.json files — renames/removals break model loading.
EXPECTED_FEATURE_NAMES = [
    "lob_bybit_depth_imbalance",
    "lob_bybit_book_slope",
    "lob_bybit_book_curvature",
    "lob_bybit_relative_spread",
    "lob_bybit_microprice_dev",
    "lob_bybit_near_touch_depth",
]


def _make_book(
    *,
    bid_quantities: list[int] | None = None,
    ask_quantities: list[int] | None = None,
) -> OrderBook:
    """5-level synthetic Bybit book in cents/micro-coin units."""
    bid_quantities = bid_quantities or [5_000_000, 4_000_000, 3_000_000, 2_000_000, 1_000_000]
    ask_quantities = ask_quantities or [4_500_000, 3_500_000, 2_500_000, 1_500_000, 500_000]
    return OrderBook(
        contract_id="BYBIT-PERP-BTCUSDT",
        yes_bids=[
            OrderBookLevel(price_cents=6543210 - 10 * i, quantity=q)
            for i, q in enumerate(bid_quantities)
        ],
        yes_asks=[
            OrderBookLevel(price_cents=6543230 + 10 * i, quantity=q)
            for i, q in enumerate(ask_quantities)
        ],
        timestamp=datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC),
    )


class TestFeatureNamesStable:
    def test_names_match_expected_schema(self) -> None:
        assert FEATURE_NAMES == EXPECTED_FEATURE_NAMES

    def test_extract_returns_exactly_the_declared_names(self) -> None:
        assert list(extract_bybit_lob_features(None).keys()) == EXPECTED_FEATURE_NAMES
        assert list(extract_bybit_lob_features(_make_book()).keys()) == EXPECTED_FEATURE_NAMES


class TestExtractBybitLobFeatures:
    def test_none_book_is_all_nan(self) -> None:
        features = extract_bybit_lob_features(None)
        assert all(math.isnan(v) for v in features.values())

    def test_empty_book_is_all_nan(self) -> None:
        empty = OrderBook(contract_id="BYBIT-PERP-BTCUSDT")
        features = extract_bybit_lob_features(empty)
        assert all(math.isnan(v) for v in features.values())

    def test_full_book_yields_finite_values(self) -> None:
        features = extract_bybit_lob_features(_make_book())
        assert all(math.isfinite(v) for v in features.values()), features

    def test_depth_imbalance_sign_and_range(self) -> None:
        bid_heavy = extract_bybit_lob_features(
            _make_book(ask_quantities=[100_000, 100_000, 100_000, 100_000, 100_000])
        )
        assert 0.0 < bid_heavy["lob_bybit_depth_imbalance"] <= 1.0
        ask_heavy = extract_bybit_lob_features(
            _make_book(bid_quantities=[100_000, 100_000, 100_000, 100_000, 100_000])
        )
        assert -1.0 <= ask_heavy["lob_bybit_depth_imbalance"] < 0.0

    def test_relative_spread_positive_and_tiny(self) -> None:
        features = extract_bybit_lob_features(_make_book())
        # 20 cents on a ~$65k mid
        assert 0.0 < features["lob_bybit_relative_spread"] < 1e-4

    def test_microprice_dev_sign_follows_touch_imbalance(self) -> None:
        # More bid than ask quantity at the touch → microprice above mid.
        bid_pressure = extract_bybit_lob_features(
            _make_book(
                bid_quantities=[9_000_000, 1_000_000, 1_000_000, 1_000_000, 1_000_000],
                ask_quantities=[1_000_000, 1_000_000, 1_000_000, 1_000_000, 1_000_000],
            )
        )
        assert bid_pressure["lob_bybit_microprice_dev"] > 0.0
        ask_pressure = extract_bybit_lob_features(
            _make_book(
                bid_quantities=[1_000_000, 1_000_000, 1_000_000, 1_000_000, 1_000_000],
                ask_quantities=[9_000_000, 1_000_000, 1_000_000, 1_000_000, 1_000_000],
            )
        )
        assert ask_pressure["lob_bybit_microprice_dev"] < 0.0

    def test_near_touch_depth_in_unit_interval(self) -> None:
        features = extract_bybit_lob_features(_make_book())
        assert 0.0 < features["lob_bybit_near_touch_depth"] <= 1.0

    def test_book_slope_negative_for_decaying_depth(self) -> None:
        # Depth strictly decreasing away from the touch → negative slope.
        features = extract_bybit_lob_features(_make_book())
        assert features["lob_bybit_book_slope"] < 0.0


class TestExtractorWiring:
    @pytest.fixture
    def prices(self) -> pd.DataFrame:
        n = 100
        rng = np.random.default_rng(7)
        close = 65000.0 + np.cumsum(rng.standard_normal(n) * 50)
        return pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC"),
                "open": close - 10,
                "high": close + 60,
                "low": close - 60,
                "close": close,
                "volume": np.full(n, 1e6),
            }
        )

    @pytest.fixture
    def meta(self) -> ContractMetadata:
        return ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="TEST-BTC",
            extra={
                "asset": "BTC",
                "strike": 65000,
                "expiry_year": 2024,
                "expiry_month": 6,
                "expiry_day": 1,
            },
        )

    def test_family_registered_in_feature_names(self) -> None:
        names = CryptoFeatureExtractor().feature_names()
        for name in EXPECTED_FEATURE_NAMES:
            assert name in names

    def test_family_is_supplementary_not_core(self) -> None:
        extractor = CryptoFeatureExtractor()
        core = set(extractor.core_feature_names())
        for name in EXPECTED_FEATURE_NAMES:
            assert name not in core

    def test_extract_without_book_is_nan(self, prices, meta) -> None:
        features = CryptoFeatureExtractor().extract(prices, meta, datetime(2024, 4, 1, tzinfo=UTC))
        for name in EXPECTED_FEATURE_NAMES:
            assert math.isnan(features[name]), name

    def test_extract_with_book_is_finite(self, prices, meta) -> None:
        features = CryptoFeatureExtractor().extract(
            prices,
            meta,
            datetime(2024, 4, 1, tzinfo=UTC),
            lob_orderbook=_make_book(),
        )
        for name in EXPECTED_FEATURE_NAMES:
            assert math.isfinite(features[name]), name
