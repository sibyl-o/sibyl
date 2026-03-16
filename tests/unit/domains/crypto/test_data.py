"""Tests for crypto data pipeline: schema, fetcher, store."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime

import pytest

from sibyl.domains.crypto.data.schema import (
    ContractSnapshot,
    FundingRate,
    MacroPoint,
    OpenInterestBar,
    PriceBar,
    VolPoint,
)
from sibyl.domains.crypto.data.store import CryptoDataStore


class TestPriceBar:
    def test_frozen(self):
        bar = PriceBar(
            timestamp=datetime(2024, 1, 1, tzinfo=UTC),
            open=42000,
            high=43000,
            low=41000,
            close=42500,
            volume=1000,
        )
        with pytest.raises(AttributeError):
            bar.close = 99999  # type: ignore[misc]

    def test_fields(self):
        ts = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
        bar = PriceBar(
            timestamp=ts,
            open=100,
            high=110,
            low=90,
            close=105,
            volume=500,
        )
        assert bar.timestamp == ts
        assert bar.open == 100
        assert bar.high == 110
        assert bar.low == 90
        assert bar.close == 105
        assert bar.volume == 500


class TestContractSnapshot:
    def test_fields(self):
        snap = ContractSnapshot(
            ticker="KXBTC-260215-T95000",
            asset="BTC",
            strike=95000,
            direction="above",
            expiry=datetime(2026, 2, 15, tzinfo=UTC),
            yes_bid=55,
            yes_ask=58,
            volume=1200,
            captured_at=datetime(2026, 2, 10, tzinfo=UTC),
        )
        assert snap.ticker == "KXBTC-260215-T95000"
        assert snap.strike == 95000


class TestCryptoDataStore:
    def test_save_and_load(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [
            PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500),
            PriceBar(datetime(2024, 1, 2, tzinfo=UTC), 105, 115, 95, 110, 600),
            PriceBar(datetime(2024, 1, 3, tzinfo=UTC), 110, 120, 100, 115, 700),
        ]
        count = store.save("BTC", "1d", bars)
        assert count == 3

        df = store.load("BTC", "1d")
        assert len(df) == 3
        assert list(df.columns) == ["timestamp", "open", "high", "low", "close", "volume"]

    def test_merge_deduplicates(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars1 = [
            PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500),
            PriceBar(datetime(2024, 1, 2, tzinfo=UTC), 105, 115, 95, 110, 600),
        ]
        store.save("BTC", "1d", bars1)

        bars2 = [
            PriceBar(datetime(2024, 1, 2, tzinfo=UTC), 106, 116, 96, 111, 650),  # Updated
            PriceBar(datetime(2024, 1, 3, tzinfo=UTC), 110, 120, 100, 115, 700),
        ]
        count = store.save("BTC", "1d", bars2)
        assert count == 3  # Deduped

        df = store.load("BTC", "1d")
        # The Jan 2 bar should have the updated close price
        jan2 = df[df["timestamp"].dt.day == 2].iloc[0]
        assert jan2["close"] == 111

    def test_load_with_date_filter(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [
            PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500),
            PriceBar(datetime(2024, 6, 1, tzinfo=UTC), 200, 210, 190, 205, 600),
            PriceBar(datetime(2024, 12, 1, tzinfo=UTC), 300, 310, 290, 305, 700),
        ]
        store.save("BTC", "1d", bars)

        df = store.load(
            "BTC",
            "1d",
            start=datetime(2024, 3, 1, tzinfo=UTC),
            end=datetime(2024, 9, 1, tzinfo=UTC),
        )
        assert len(df) == 1
        assert df.iloc[0]["close"] == 205

    def test_load_missing_returns_empty(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        df = store.load("BTC", "1d")
        assert df.empty

    def test_has_data(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        assert not store.has_data("BTC", "1d")

        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)
        assert store.has_data("BTC", "1d")

    def test_row_count(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        assert store.row_count("BTC", "1d") == 0

        bars = [
            PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500),
            PriceBar(datetime(2024, 1, 2, tzinfo=UTC), 105, 115, 95, 110, 600),
        ]
        store.save("BTC", "1d", bars)
        assert store.row_count("BTC", "1d") == 2

    def test_save_empty_returns_zero(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        assert store.save("BTC", "1d", []) == 0


# ── Supplementary data storage ─────────────────────────


class TestFundingRateStorage:
    def test_save_load_funding_rates(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        rates = [
            FundingRate(datetime(2024, 1, 1, 8, 0, tzinfo=UTC), 0.0001),
            FundingRate(datetime(2024, 1, 1, 16, 0, tzinfo=UTC), -0.0002),
        ]
        count = store.save_funding_rates("BTC", rates)
        assert count == 2

        df = store.load_funding_rates("BTC")
        assert len(df) == 2
        assert list(df.columns) == ["timestamp", "rate"]
        assert df.iloc[0]["rate"] == pytest.approx(0.0001)

    def test_empty_returns_zero(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        assert store.save_funding_rates("BTC", []) == 0

    def test_load_missing_returns_empty(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        df = store.load_funding_rates("BTC")
        assert df.empty


class TestOpenInterestStorage:
    def test_save_load_open_interest(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [
            OpenInterestBar(datetime(2024, 1, 1, tzinfo=UTC), 50000.0),
            OpenInterestBar(datetime(2024, 1, 2, tzinfo=UTC), 52000.0),
        ]
        count = store.save_open_interest("BTC", bars)
        assert count == 2

        df = store.load_open_interest("BTC")
        assert len(df) == 2
        assert df.iloc[1]["oi"] == pytest.approx(52000.0)


class TestIVStorage:
    def test_save_load_iv(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        points = [
            VolPoint(datetime(2024, 1, 1, tzinfo=UTC), 0.65),
            VolPoint(datetime(2024, 1, 2, tzinfo=UTC), 0.62),
        ]
        count = store.save_iv("BTC", points)
        assert count == 2

        df = store.load_iv("BTC")
        assert len(df) == 2
        assert df.iloc[0]["vol"] == pytest.approx(0.65)


class TestMacroStorage:
    def test_save_load_macro(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        points = [
            MacroPoint(datetime(2024, 1, 2, tzinfo=UTC), 13.5),
            MacroPoint(datetime(2024, 1, 3, tzinfo=UTC), 14.2),
        ]
        count = store.save_macro("VIXCLS", points)
        assert count == 2

        df = store.load_macro("VIXCLS")
        assert len(df) == 2
        assert df.iloc[0]["value"] == pytest.approx(13.5)


# ── Staleness / freshness tests ─────────────────────────


class TestLoadWithMetadata:
    """Tests for load_with_metadata() method."""

    def test_returns_all_keys(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        result = store.load_with_metadata("BTC", "1d")
        assert "df" in result
        assert "fetched_at" in result
        assert "age_seconds" in result
        assert "is_stale" in result
        assert "row_count" in result

    def test_fresh_data_not_stale(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        result = store.load_with_metadata("BTC", "1d", max_age_seconds=7200.0)
        assert result["is_stale"] is False
        assert result["age_seconds"] < 10.0  # just written
        assert result["row_count"] == 1
        assert result["fetched_at"] is not None
        assert len(result["df"]) == 1

    def test_stale_data_detected(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        # Set mtime to 2 hours ago
        path = store._path("BTC", "1d")
        old_time = time.time() - 7201
        os.utime(path, (old_time, old_time))

        result = store.load_with_metadata("BTC", "1d", max_age_seconds=7200.0)
        assert result["is_stale"] is True
        assert result["age_seconds"] > 7200.0

    def test_missing_file_is_stale(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")

        result = store.load_with_metadata("BTC", "1d")
        assert result["is_stale"] is True
        assert result["fetched_at"] is None
        assert result["age_seconds"] == float("inf")
        assert result["row_count"] == 0
        assert result["df"].empty

    def test_custom_threshold(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        # Set mtime to 5 seconds ago
        path = store._path("BTC", "1d")
        old_time = time.time() - 5
        os.utime(path, (old_time, old_time))

        # 3-second threshold -> stale
        result = store.load_with_metadata("BTC", "1d", max_age_seconds=3.0)
        assert result["is_stale"] is True

        # 60-second threshold -> fresh
        result = store.load_with_metadata("BTC", "1d", max_age_seconds=60.0)
        assert result["is_stale"] is False

    def test_date_filtering_works(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [
            PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500),
            PriceBar(datetime(2024, 6, 1, tzinfo=UTC), 200, 210, 190, 205, 600),
            PriceBar(datetime(2024, 12, 1, tzinfo=UTC), 300, 310, 290, 305, 700),
        ]
        store.save("BTC", "1d", bars)

        result = store.load_with_metadata(
            "BTC",
            "1d",
            start=datetime(2024, 3, 1, tzinfo=UTC),
            end=datetime(2024, 9, 1, tzinfo=UTC),
        )
        # Only the June bar matches the filter
        assert result["row_count"] == 1
        assert len(result["df"]) == 1


class TestCheckFreshness:
    """Tests for check_freshness() method."""

    def test_returns_all_keys(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        result = store.check_freshness("BTC", "1d")
        assert "exists" in result
        assert "fetched_at" in result
        assert "age_seconds" in result
        assert "is_stale" in result
        assert "row_count" in result
        assert "path" in result

    def test_fresh_file(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [
            PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500),
            PriceBar(datetime(2024, 1, 2, tzinfo=UTC), 105, 115, 95, 110, 600),
        ]
        store.save("BTC", "1d", bars)

        result = store.check_freshness("BTC", "1d", max_age_seconds=7200.0)
        assert result["exists"] is True
        assert result["is_stale"] is False
        assert result["row_count"] == 2
        assert result["age_seconds"] < 10.0
        assert result["fetched_at"] is not None
        assert "BTC_1d.parquet" in result["path"]

    def test_stale_file(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        # Set mtime to 3 hours ago
        path = store._path("BTC", "1d")
        old_time = time.time() - 10800
        os.utime(path, (old_time, old_time))

        result = store.check_freshness("BTC", "1d", max_age_seconds=7200.0)
        assert result["exists"] is True
        assert result["is_stale"] is True
        assert result["age_seconds"] > 7200.0
        assert result["row_count"] == 1

    def test_missing_file(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")

        result = store.check_freshness("BTC", "1d")
        assert result["exists"] is False
        assert result["is_stale"] is True
        assert result["fetched_at"] is None
        assert result["age_seconds"] == float("inf")
        assert result["row_count"] == 0

    def test_custom_threshold(self, tmp_path):
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        # Set mtime to 30 seconds ago
        path = store._path("BTC", "1d")
        old_time = time.time() - 30
        os.utime(path, (old_time, old_time))

        # 10-second threshold -> stale
        result = store.check_freshness("BTC", "1d", max_age_seconds=10.0)
        assert result["is_stale"] is True

        # 120-second threshold -> fresh
        result = store.check_freshness("BTC", "1d", max_age_seconds=120.0)
        assert result["is_stale"] is False

    def test_does_not_return_dataframe(self, tmp_path):
        """check_freshness should be lightweight — no DataFrame in result."""
        store = CryptoDataStore(data_dir=tmp_path / "crypto")
        bars = [PriceBar(datetime(2024, 1, 1, tzinfo=UTC), 100, 110, 90, 105, 500)]
        store.save("BTC", "1d", bars)

        result = store.check_freshness("BTC", "1d")
        assert "df" not in result
