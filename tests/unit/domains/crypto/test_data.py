"""Tests for crypto data pipeline: schema, fetcher, store."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.crypto.data.schema import ContractSnapshot, PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore


class TestPriceBar:
    def test_frozen(self):
        bar = PriceBar(
            timestamp=datetime(2024, 1, 1, tzinfo=UTC),
            open=42000, high=43000, low=41000, close=42500, volume=1000,
        )
        with pytest.raises(AttributeError):
            bar.close = 99999  # type: ignore[misc]

    def test_fields(self):
        ts = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
        bar = PriceBar(
            timestamp=ts, open=100, high=110, low=90, close=105, volume=500,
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
            "BTC", "1d",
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
