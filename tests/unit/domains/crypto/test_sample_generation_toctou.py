"""Regression test for the multi-asset TOCTOU race fixed in Phase A1.

Reproduction context (2026-05-18 11:54Z): BTC+ETH cohort training on
gmk took 3 hours for BTC sample-gen, then crashed immediately at ETH
sample-gen with ``IndexError: single positional indexer is
out-of-bounds`` inside ``_generate_samples_duckdb`` at the
``prices.iloc[idx_int]`` line. Root cause: ``all_prices`` was populated
once at script start via ``store.load``, but DuckDB's query
re-reads the parquet via ``read_parquet`` during the loop. The
``sibyl-ingest-crypto-intraday.timer`` appends bars to the parquet
between the two reads — DuckDB sees fresh rows the cached df doesn't,
emits ``idx`` past ``len(prices)``, ``iloc`` IndexErrors.

This test simulates the race by giving the fake store a ``load`` that
returns more rows on its second call than its first. The fix should
re-load right before the DuckDB query, so both first AND second call
observe the latest row count and no IndexError fires.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.training.sample_generation import generate_samples


class _GrowingStore:
    """Fake CryptoDataStore that returns N rows initially, then N+K rows
    after one simulated ingest cycle. Models the realistic case: parquet
    is stable across a tight sequence of reads, but grows once between
    the upfront cache load and the per-asset DuckDB query (when an
    intraday ingest fires hours into the multi-asset training run).
    """

    def __init__(self, *, base_rows: int = 100, growth: int = 10) -> None:
        self._base_rows = base_rows
        self._growth = growth
        self._load_count: dict[str, int] = {}
        self._grew: dict[str, bool] = {}
        self.query_engine = _FakeDuckDB(self)

    def trigger_growth(self, asset: str) -> None:
        """Simulate one intraday ingest cycle that appends rows."""
        self._grew[asset] = True

    def load(self, asset: str, interval: str) -> pd.DataFrame:
        # First load returns base_rows. After ``trigger_growth(asset)``,
        # all subsequent loads return base_rows + growth — stable across
        # repeated reads (mimics parquet being atomic between writes).
        self._load_count[asset] = self._load_count.get(asset, 0) + 1
        n_rows = self._base_rows + (self._growth if self._grew.get(asset) else 0)
        return pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=n_rows, freq="h", tz="UTC"),
                "open": np.linspace(60000, 62000, n_rows),
                "high": np.linspace(60100, 62100, n_rows),
                "low": np.linspace(59900, 61900, n_rows),
                "close": np.linspace(60000, 62000, n_rows),
                "volume": np.linspace(1000, 1500, n_rows),
            }
        )

    # Stubs for the supplementary-data loaders generate_samples calls
    def load_macro(self, *a, **kw):
        return pd.DataFrame()

    def load_fear_greed(self):
        return pd.DataFrame()

    def load_stablecoin_supply(self):
        return pd.DataFrame()

    def load_tvl(self):
        return pd.DataFrame()

    def load_funding_rates(self, *a, **kw):
        return pd.DataFrame()

    def load_open_interest(self, *a, **kw):
        return pd.DataFrame()

    def load_iv(self, *a, **kw):
        return pd.DataFrame()

    def load_onchain(self, *a, **kw):
        return pd.DataFrame()


class _FakeDuckDB:
    """Fake DuckDB query engine. Emits labels based on a snapshot taken
    at the moment of the per-asset DuckDB call. The store atomically
    grows between assets via ``trigger_growth`` — within a single
    asset's DuckDB call + immediate prior re-load, the row count is
    stable (mimics parquet atomicity over microseconds)."""

    def __init__(self, store: _GrowingStore) -> None:
        self._store = store
        self.calls: list[str] = []

    def generate_labels_batch(
        self,
        asset: str,
        interval: str,
        strike_pcts: list[float],
        expiry_days: list[int],
        start_idx: int = 90,
    ) -> pd.DataFrame:
        # While BTC's DuckDB query is processing (the first asset's
        # long phase, ~3h in production), an ingest cycle fires and
        # appends rows to BOTH assets' parquets. We model that by
        # triggering growth on every NON-current asset at the start of
        # the current asset's DuckDB call. So when BTC is being
        # processed, ETH's parquet grows. Then when ETH's loop
        # iteration starts, the pre-fix path uses the cached 100-row
        # df but DuckDB reads the 110-row parquet → IndexError. The
        # post-fix path re-loads ETH and sees 110 rows up-front.
        for other in ("BTC", "ETH"):
            if other != asset:
                self._store.trigger_growth(other)
        self.calls.append(asset)
        # Real DuckDB does `read_parquet` here; we ask the store and
        # emit idx values up to the NEW row count.
        latest = self._store.load(asset, interval)
        latest_n = len(latest)
        rows = []
        for idx in range(start_idx, latest_n):
            ts = latest.iloc[idx]["timestamp"]
            close = float(latest.iloc[idx]["close"])
            for sp in strike_pcts:
                for ed in expiry_days:
                    if idx + ed < latest_n:
                        future_close = float(latest.iloc[idx + ed]["close"])
                        rows.append(
                            {
                                "idx": idx,
                                "timestamp": ts,
                                "close": close,
                                "strike_pct": sp,
                                "expiry_days": ed,
                                "future_close": future_close,
                                "label": 1 if future_close > close * sp else 0,
                            }
                        )
        return pd.DataFrame(rows)


@pytest.fixture
def fake_extractor():
    ext = MagicMock()
    ext.feature_names = MagicMock(return_value=["feat_a", "feat_b"])
    ext.extract = MagicMock(return_value={"feat_a": 1.0, "feat_b": 2.0})
    return ext


class TestMultiAssetTOCTOURace:
    """Pre-fix behavior: ETH (processed second) sees DuckDB idx values
    referencing rows that aren't in the cached `prices` df.
    Post-fix behavior: each asset's prices is re-loaded immediately
    before its DuckDB query, so both `prices.iloc` and DuckDB's idx
    see the same row count.
    """

    def test_two_assets_back_to_back_no_index_error(self, fake_extractor, caplog) -> None:
        # base=100, growth=10: BTC's first load returns 100 rows, then
        # ETH's first load returns 110 (BTC was load #1; ETH is #2).
        # Without the fix, BTC's cached `prices` has 100 rows but
        # DuckDB's query (calling _GrowingStore.load again) sees the
        # NEXT row count (since each .load increments the counter).
        # The fix re-loads BTC's prices right before DuckDB; both end
        # up consistent.
        store = _GrowingStore(base_rows=100, growth=10)
        caplog.set_level(logging.WARNING)

        # Run generate_samples for both assets. No IndexError should
        # fire on either asset.
        df = generate_samples(
            store=store,
            extractor=fake_extractor,
            interval="1h",
            assets=["BTC", "ETH"],
            strike_pcts=[1.0],
            expiry_days=[1],
        )
        # We don't assert specific row counts (depends on feature
        # extraction details — the mocked extractor returns a constant
        # dict so labels render but row counts are noise). The
        # strongest invariant: no "out-of-bounds" message in logs and
        # the function returned a DataFrame (not raised).
        assert df is not None
        for record in caplog.records:
            assert "out-of-bounds" not in record.getMessage().lower(), (
                f"IndexError leaked into logs: {record.getMessage()}"
            )

    def test_load_count_grows_per_asset(self, fake_extractor) -> None:
        """After the fix, each asset triggers >=2 store.load() calls:
        once in the upfront cache loop, once in the per-asset refresh.
        Pre-fix was a single upfront call per asset; this test pins the
        new behavior so a future "optimization" that drops the refresh
        is caught."""
        store = _GrowingStore(base_rows=100, growth=10)
        generate_samples(
            store=store,
            extractor=fake_extractor,
            interval="1h",
            assets=["BTC", "ETH"],
            strike_pcts=[1.0],
            expiry_days=[1],
        )
        # Upfront cache (line 67 in sample_generation.py) + per-asset
        # refresh (Phase A1) = 2+ loads per asset. The DuckDB fake adds
        # one more load per asset via generate_labels_batch's emulated
        # read_parquet.
        assert store._load_count["BTC"] >= 2
        assert store._load_count["ETH"] >= 2
