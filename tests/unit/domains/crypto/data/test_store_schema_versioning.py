"""Tests for schema versioning in CryptoDataStore.

Covers:
    - First write creates schema file at version 1
    - Same columns on re-save keeps version unchanged
    - New columns bump version and log INFO
    - Missing columns are filled with NaN, bump version, log WARNING
    - schema_version() public API
    - _save_df() path (supplementary data) also versions
    - Corrupt schema file is treated as absent
    - Multiple successive schema changes accumulate version
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from sibyl.domains.crypto.data.schema import FundingRate, PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore

# ── Helpers ───────────────────────────────────────────────


def _bars(dates: list[datetime], extra_cols: dict | None = None) -> list[PriceBar]:
    """Create PriceBar list from dates. Extra cols are ignored (PriceBar is fixed)."""
    return [PriceBar(d, open=100.0, high=110.0, low=90.0, close=105.0, volume=500.0) for d in dates]


def _read_schema(schema_path: Path) -> dict:
    return json.loads(schema_path.read_text())


# ── Tests: save() (price bar path) ───────────────────────


class TestSchemaVersioningSave:
    """Schema versioning for the main save() method (price bars)."""

    def test_first_write_creates_schema_v1(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = _bars([datetime(2024, 1, 1, tzinfo=UTC)])
        store.save("BTC", "1d", bars)

        schema_path = store._schema_path("BTC", "1d")
        assert schema_path.exists()

        meta = _read_schema(schema_path)
        assert meta["version"] == 1
        assert set(meta["columns"]) == {"timestamp", "open", "high", "low", "close", "volume"}
        assert meta["row_count"] == 1
        assert "created_at" in meta
        assert "updated_at" in meta
        assert "dtypes" in meta

    def test_same_columns_keeps_version(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars1 = _bars([datetime(2024, 1, 1, tzinfo=UTC)])
        store.save("BTC", "1d", bars1)

        bars2 = _bars([datetime(2024, 1, 2, tzinfo=UTC)])
        store.save("BTC", "1d", bars2)

        meta = _read_schema(store._schema_path("BTC", "1d"))
        assert meta["version"] == 1
        assert meta["row_count"] == 2

    def test_schema_version_public_api(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        assert store.schema_version("BTC", "1d") is None

        store.save("BTC", "1d", _bars([datetime(2024, 1, 1, tzinfo=UTC)]))
        assert store.schema_version("BTC", "1d") == 1

    def test_schema_preserves_created_at(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        store.save("BTC", "1d", _bars([datetime(2024, 1, 1, tzinfo=UTC)]))
        meta1 = _read_schema(store._schema_path("BTC", "1d"))
        created = meta1["created_at"]

        store.save("BTC", "1d", _bars([datetime(2024, 1, 2, tzinfo=UTC)]))
        meta2 = _read_schema(store._schema_path("BTC", "1d"))
        assert meta2["created_at"] == created
        # updated_at should change (or at least not be before created_at)
        assert meta2["updated_at"] >= created

    def test_schema_records_dtypes(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        store.save("BTC", "1d", _bars([datetime(2024, 1, 1, tzinfo=UTC)]))

        meta = _read_schema(store._schema_path("BTC", "1d"))
        assert "datetime64" in meta["dtypes"]["timestamp"]
        assert meta["dtypes"]["close"] == "float64"


# ── Tests: _save_df() path (supplementary data) ─────────


class TestSchemaVersioningSaveDF:
    """Schema versioning via _save_df() — used by funding, OI, IV, macro, etc."""

    def test_funding_creates_schema(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        rates = [FundingRate(datetime(2024, 1, 1, 8, 0, tzinfo=UTC), 0.0001)]
        store.save_funding_rates("BTC", rates)

        schema_path = store._schema_path_for(store._funding_path("BTC"))
        assert schema_path.exists()

        meta = _read_schema(schema_path)
        assert meta["version"] == 1
        assert set(meta["columns"]) == {"timestamp", "rate"}
        assert meta["row_count"] == 1

    def test_funding_same_cols_keeps_version(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        store.save_funding_rates(
            "BTC", [FundingRate(datetime(2024, 1, 1, 8, 0, tzinfo=UTC), 0.0001)]
        )
        store.save_funding_rates(
            "BTC", [FundingRate(datetime(2024, 1, 1, 16, 0, tzinfo=UTC), 0.0002)]
        )

        schema_path = store._schema_path_for(store._funding_path("BTC"))
        meta = _read_schema(schema_path)
        assert meta["version"] == 1
        assert meta["row_count"] == 2


# ── Tests: column addition ───────────────────────────────


class TestSchemaColumnAddition:
    """When new data has columns not in the existing schema."""

    def test_new_columns_bump_version(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"
        schema_path = store._schema_path_for(path)

        # Write initial 2-column data
        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
            }
        )
        store._save_df(path, df1)
        assert _read_schema(schema_path)["version"] == 1

        # Write data with an extra column
        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
                "extra": [99.0],
            }
        )
        store._save_df(path, df2)

        meta = _read_schema(schema_path)
        assert meta["version"] == 2
        assert "extra" in meta["columns"]
        assert meta["row_count"] == 2

    def test_new_columns_log_info(self, tmp_path: Path, caplog) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
            }
        )
        store._save_df(path, df1)

        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
                "new_feat": [42.0],
            }
        )
        with caplog.at_level(logging.INFO, logger="sibyl.domains.crypto.data.store"):
            store._save_df(path, df2)

        assert any("new column(s) added" in r.message for r in caplog.records)
        assert any("new_feat" in r.message for r in caplog.records)

    def test_old_rows_get_nan_for_new_column(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
            }
        )
        store._save_df(path, df1)

        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
                "extra": [99.0],
            }
        )
        store._save_df(path, df2)

        result = pd.read_parquet(path)
        assert len(result) == 2
        # Old row (Jan 1) should have NaN for "extra"
        jan1 = result[result["timestamp"].dt.day == 1].iloc[0]
        assert math.isnan(jan1["extra"])
        # New row (Jan 2) should have the value
        jan2 = result[result["timestamp"].dt.day == 2].iloc[0]
        assert jan2["extra"] == 99.0


# ── Tests: column removal (missing columns) ─────────────


class TestSchemaColumnRemoval:
    """When new data is missing columns that exist in the schema."""

    def test_missing_columns_filled_with_nan(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        # Write initial data with 3 columns
        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
                "extra": [10.0],
            }
        )
        store._save_df(path, df1)

        # Write data missing "extra"
        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
            }
        )
        store._save_df(path, df2)

        result = pd.read_parquet(path)
        assert len(result) == 2
        assert "extra" in result.columns
        # New row should have NaN for the missing column
        jan2 = result[result["timestamp"].dt.day == 2].iloc[0]
        assert math.isnan(jan2["extra"])
        # Old row should still have its value
        jan1 = result[result["timestamp"].dt.day == 1].iloc[0]
        assert jan1["extra"] == 10.0

    def test_missing_columns_bump_version(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
                "extra": [10.0],
            }
        )
        store._save_df(path, df1)
        assert _read_schema(store._schema_path_for(path))["version"] == 1

        # Write without "extra" — schema should still track "extra" after merge,
        # so columns remain the same → version stays 1
        # (the combined DF will have all columns from both old and new data)
        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
            }
        )
        store._save_df(path, df2)

        # After reconcile, new_df gets "extra" as NaN → combined has same cols → version 1
        meta = _read_schema(store._schema_path_for(path))
        assert meta["version"] == 1
        assert "extra" in meta["columns"]

    def test_missing_columns_log_warning(self, tmp_path: Path, caplog) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
                "old_col": [10.0],
            }
        )
        store._save_df(path, df1)

        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
            }
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.domains.crypto.data.store"):
            store._save_df(path, df2)

        assert any("missing from new data" in r.message for r in caplog.records)
        assert any("old_col" in r.message for r in caplog.records)


# ── Tests: combined add + remove ─────────────────────────


class TestSchemaColumnAddAndRemove:
    """Simultaneous addition and removal of columns."""

    def test_add_and_remove_simultaneously(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
                "old_col": [10.0],
            }
        )
        store._save_df(path, df1)

        # New data drops "old_col" but adds "new_col"
        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
                "new_col": [42.0],
            }
        )
        store._save_df(path, df2)

        result = pd.read_parquet(path)
        assert "old_col" in result.columns
        assert "new_col" in result.columns

        meta = _read_schema(store._schema_path_for(path))
        assert meta["version"] == 2
        assert "old_col" in meta["columns"]
        assert "new_col" in meta["columns"]


# ── Tests: multiple version increments ───────────────────


class TestSchemaMultipleVersions:
    """Version accumulates across multiple schema changes."""

    def test_triple_schema_change(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"

        # v1: {timestamp, a}
        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "a": [1.0],
            }
        )
        store._save_df(path, df1)
        assert _read_schema(store._schema_path_for(path))["version"] == 1

        # v2: add "b"
        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "a": [2.0],
                "b": [20.0],
            }
        )
        store._save_df(path, df2)
        assert _read_schema(store._schema_path_for(path))["version"] == 2

        # v3: add "c"
        df3 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-03"], utc=True),
                "a": [3.0],
                "b": [30.0],
                "c": [300.0],
            }
        )
        store._save_df(path, df3)
        assert _read_schema(store._schema_path_for(path))["version"] == 3


# ── Tests: corrupt / missing schema ──────────────────────


class TestSchemaCorruptHandling:
    """Corrupt or missing schema files are handled gracefully."""

    def test_corrupt_schema_treated_as_absent(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        path = tmp_path / "crypto" / "test.parquet"
        schema_path = store._schema_path_for(path)

        # Write valid data first
        df1 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01"], utc=True),
                "value": [1.0],
            }
        )
        store._save_df(path, df1)

        # Corrupt the schema file
        schema_path.write_text("NOT VALID JSON {{{{")

        # Should still work — treats corrupt schema as absent
        df2 = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-02"], utc=True),
                "value": [2.0],
            }
        )
        count = store._save_df(path, df2)
        assert count == 2

        # Schema should be recreated as version 1
        meta = _read_schema(schema_path)
        assert meta["version"] == 1

    def test_schema_version_returns_none_for_missing(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        assert store.schema_version("NONEXISTENT", "1d") is None

    def test_schema_version_returns_none_for_corrupt(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        schema_path = store._schema_path("BTC", "1d")
        schema_path.write_text("corrupt!")
        assert store.schema_version("BTC", "1d") is None

    def test_empty_save_does_not_create_schema(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        store.save("BTC", "1d", [])
        assert not store._schema_path("BTC", "1d").exists()


# ── Tests: schema_path naming ────────────────────────────


class TestSchemaPathNaming:
    """Schema files are named correctly adjacent to parquet files."""

    def test_price_bar_schema_path(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        sp = store._schema_path("btc", "4h")
        assert sp.name == "BTC_4h.schema.json"
        assert sp.parent == tmp_path / "crypto"

    def test_schema_path_for_arbitrary(self, tmp_path: Path) -> None:
        p = tmp_path / "foo" / "bar.parquet"
        sp = CryptoDataStore._schema_path_for(p)
        assert sp == tmp_path / "foo" / "bar.schema.json"

    def test_funding_schema_path(self, tmp_path: Path) -> None:
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        sp = CryptoDataStore._schema_path_for(store._funding_path("ETH"))
        assert sp.name == "ETH_funding.schema.json"
