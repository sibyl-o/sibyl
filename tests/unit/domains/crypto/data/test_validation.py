"""Tests for pydantic response validation models."""

from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from sibyl.domains.crypto.data.validation import (
    BinanceKline,
    BybitFundingRateEntry,
    BybitOpenInterestEntry,
    CoinMetricsRow,
    FearGreedEntry,
    FREDObservation,
    OKXFundingRateEntry,
    OKXOpenInterestEntry,
    ValidationStats,
    validate_rows,
)

# ── BinanceKline ──────────────────────────────────────────────


class TestBinanceKline:
    def test_valid_kline(self):
        kline = BinanceKline(
            timestamp_ms=1700000000000,
            open=42000.0,
            high=43000.0,
            low=41000.0,
            close=42500.0,
            volume=1234.5,
        )
        assert kline.open == 42000.0
        assert kline.volume == 1234.5

    def test_from_raw_valid(self):
        row = [1700000000000, "42000.0", "43000.0", "41000.0", "42500.0", "1234.5"]
        kline = BinanceKline.from_raw(row)
        assert kline.timestamp_ms == 1700000000000
        assert kline.close == 42500.0

    def test_from_raw_with_extra_fields(self):
        """Binance klines have 12 fields; we only validate first 6."""
        row = [
            1700000000000,
            "42000",
            "43000",
            "41000",
            "42500",
            "1234",
            1700086399999,
            "52000000",
            5000,
            "1230.5",
            "51500000",
            "0",
        ]
        kline = BinanceKline.from_raw(row)
        assert kline.open == 42000.0

    def test_negative_timestamp_rejected(self):
        with pytest.raises(ValidationError, match="positive"):
            BinanceKline(
                timestamp_ms=-1,
                open=42000.0,
                high=43000.0,
                low=41000.0,
                close=42500.0,
                volume=1234.5,
            )

    def test_zero_price_rejected(self):
        with pytest.raises(ValidationError, match="price must be > 0"):
            BinanceKline(
                timestamp_ms=1700000000000,
                open=0.0,
                high=43000.0,
                low=41000.0,
                close=42500.0,
                volume=1234.5,
            )

    def test_negative_volume_rejected(self):
        with pytest.raises(ValidationError, match="volume must be >= 0"):
            BinanceKline(
                timestamp_ms=1700000000000,
                open=42000.0,
                high=43000.0,
                low=41000.0,
                close=42500.0,
                volume=-1.0,
            )

    def test_zero_volume_accepted(self):
        kline = BinanceKline(
            timestamp_ms=1700000000000,
            open=42000.0,
            high=43000.0,
            low=41000.0,
            close=42500.0,
            volume=0.0,
        )
        assert kline.volume == 0.0

    def test_high_less_than_low_rejected(self):
        with pytest.raises(ValidationError, match="high.*low"):
            BinanceKline(
                timestamp_ms=1700000000000,
                open=42000.0,
                high=40000.0,
                low=41000.0,
                close=42500.0,
                volume=1234.5,
            )

    def test_from_raw_too_short(self):
        with pytest.raises(ValueError, match="Expected list"):
            BinanceKline.from_raw([1700000000000, "42000"])

    def test_from_raw_not_a_list(self):
        with pytest.raises(ValueError, match="Expected list"):
            BinanceKline.from_raw({"ts": 123})  # type: ignore[arg-type]


# ── FREDObservation ───────────────────────────────────────────


class TestFREDObservation:
    def test_valid_observation(self):
        obs = FREDObservation(date="2024-01-02", value="13.50")
        assert obs.date == "2024-01-02"
        assert obs.value == "13.50"
        assert not obs.is_missing

    def test_missing_value_dot(self):
        obs = FREDObservation(date="2024-01-02", value=".")
        assert obs.is_missing

    def test_negative_value_valid(self):
        obs = FREDObservation(date="2024-01-02", value="-0.5")
        assert not obs.is_missing

    def test_bad_date_format(self):
        with pytest.raises(ValidationError, match="YYYY-MM-DD"):
            FREDObservation(date="01/02/2024", value="10.0")

    def test_non_numeric_value_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            FREDObservation(date="2024-01-02", value="abc")

    def test_empty_date_rejected(self):
        with pytest.raises(ValidationError, match="YYYY-MM-DD"):
            FREDObservation(date="", value="10.0")


# ── CoinMetricsRow ────────────────────────────────────────────


class TestCoinMetricsRow:
    def test_valid_row(self):
        row = CoinMetricsRow(time="2024-01-02T00:00:00.000000000Z", metric_value="12345")
        assert row.time.startswith("2024")
        assert row.metric_value == "12345"

    def test_from_raw(self):
        raw = {"time": "2024-01-02T00:00:00Z", "AdrActCnt": "999"}
        row = CoinMetricsRow.from_raw(raw, metric_key="AdrActCnt")
        assert row.metric_value == "999"

    def test_from_raw_missing_metric(self):
        raw = {"time": "2024-01-02T00:00:00Z"}
        row = CoinMetricsRow.from_raw(raw, metric_key="AdrActCnt")
        assert row.metric_value is None

    def test_bad_time_format(self):
        with pytest.raises(ValidationError, match="ISO 8601"):
            CoinMetricsRow(time="2024/01/02", metric_value="100")

    def test_non_numeric_metric_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            CoinMetricsRow(time="2024-01-02T00:00:00Z", metric_value="abc")

    def test_none_metric_accepted(self):
        row = CoinMetricsRow(time="2024-01-02T00:00:00Z", metric_value=None)
        assert row.metric_value is None


# ── FearGreedEntry ────────────────────────────────────────────


class TestFearGreedEntry:
    def test_valid_entry(self):
        entry = FearGreedEntry(value="25", timestamp="1700000000")
        assert entry.value == "25"

    def test_value_out_of_range_rejected(self):
        with pytest.raises(ValidationError, match="0-100"):
            FearGreedEntry(value="101", timestamp="1700000000")

    def test_negative_value_rejected(self):
        with pytest.raises(ValidationError, match="0-100"):
            FearGreedEntry(value="-1", timestamp="1700000000")

    def test_non_numeric_value_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            FearGreedEntry(value="abc", timestamp="1700000000")

    def test_negative_timestamp_rejected(self):
        with pytest.raises(ValidationError, match="positive"):
            FearGreedEntry(value="50", timestamp="-1")

    def test_non_numeric_timestamp_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            FearGreedEntry(value="50", timestamp="abc")

    def test_classification_optional(self):
        entry = FearGreedEntry(value="50", timestamp="1700000000")
        assert entry.value_classification == ""

    def test_boundary_values_accepted(self):
        entry_zero = FearGreedEntry(value="0", timestamp="1700000000")
        entry_hundred = FearGreedEntry(value="100", timestamp="1700000000")
        assert entry_zero.value == "0"
        assert entry_hundred.value == "100"


# ── OKXFundingRateEntry ──────────────────────────────────────


class TestOKXFundingRateEntry:
    def test_valid_entry(self):
        entry = OKXFundingRateEntry(
            fundingRate="0.0001",
            fundingTime="1700000000000",
        )
        assert float(entry.fundingRate) == pytest.approx(0.0001)

    def test_negative_rate_accepted(self):
        entry = OKXFundingRateEntry(
            fundingRate="-0.0002",
            fundingTime="1700000000000",
        )
        assert float(entry.fundingRate) < 0

    def test_non_numeric_rate_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            OKXFundingRateEntry(fundingRate="abc", fundingTime="1700000000000")

    def test_negative_time_rejected(self):
        with pytest.raises(ValidationError, match="positive"):
            OKXFundingRateEntry(fundingRate="0.0001", fundingTime="-1")


# ── BybitFundingRateEntry ────────────────────────────────────


class TestBybitFundingRateEntry:
    def test_valid_entry(self):
        entry = BybitFundingRateEntry(
            fundingRate="0.0003",
            fundingRateTimestamp="1700000000000",
        )
        assert float(entry.fundingRate) == pytest.approx(0.0003)

    def test_non_numeric_rate_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            BybitFundingRateEntry(
                fundingRate="xyz",
                fundingRateTimestamp="1700000000000",
            )

    def test_negative_timestamp_rejected(self):
        with pytest.raises(ValidationError, match="positive"):
            BybitFundingRateEntry(
                fundingRate="0.0001",
                fundingRateTimestamp="-1",
            )


# ── OKXOpenInterestEntry ─────────────────────────────────────


class TestOKXOpenInterestEntry:
    def test_valid_entry(self):
        entry = OKXOpenInterestEntry(timestamp_ms=1700000000000, oi_contracts=50000.5)
        assert entry.oi_contracts == pytest.approx(50000.5)

    def test_from_raw_valid(self):
        row = ["1700000000000", "50000.5", "500.005", "25000250.0"]
        entry = OKXOpenInterestEntry.from_raw(row)
        assert entry.timestamp_ms == 1700000000000
        assert entry.oi_contracts == pytest.approx(50000.5)

    def test_negative_oi_rejected(self):
        with pytest.raises(ValidationError, match="oi must be >= 0"):
            OKXOpenInterestEntry(timestamp_ms=1700000000000, oi_contracts=-1.0)

    def test_from_raw_too_short(self):
        with pytest.raises(ValueError, match="Expected list"):
            OKXOpenInterestEntry.from_raw([])

    def test_negative_timestamp_rejected(self):
        with pytest.raises(ValidationError, match="positive"):
            OKXOpenInterestEntry(timestamp_ms=-1, oi_contracts=100.0)


# ── BybitOpenInterestEntry ───────────────────────────────────


class TestBybitOpenInterestEntry:
    def test_valid_entry(self):
        entry = BybitOpenInterestEntry(
            openInterest="48000.0",
            timestamp="1700000000000",
        )
        assert float(entry.openInterest) == pytest.approx(48000.0)

    def test_non_numeric_oi_rejected(self):
        with pytest.raises(ValidationError, match="numeric"):
            BybitOpenInterestEntry(openInterest="abc", timestamp="1700000000000")

    def test_negative_oi_rejected(self):
        with pytest.raises(ValidationError, match=">= 0"):
            BybitOpenInterestEntry(openInterest="-1.0", timestamp="1700000000000")

    def test_negative_timestamp_rejected(self):
        with pytest.raises(ValidationError, match="positive"):
            BybitOpenInterestEntry(openInterest="1000", timestamp="-1")


# ── ValidationStats ──────────────────────────────────────────


class TestValidationStats:
    def test_empty_stats(self):
        stats = ValidationStats()
        assert stats.failure_rate == 0.0

    def test_failure_rate(self):
        stats = ValidationStats(total_rows=10, valid_rows=7, invalid_rows=3)
        assert stats.failure_rate == pytest.approx(0.3)

    def test_all_valid(self):
        stats = ValidationStats(total_rows=5, valid_rows=5, invalid_rows=0)
        assert stats.failure_rate == 0.0


# ── validate_rows ─────────────────────────────────────────────


class TestValidateRows:
    def test_all_valid(self):
        raw = [
            {"date": "2024-01-02", "value": "13.50"},
            {"date": "2024-01-03", "value": "14.20"},
        ]
        valid, stats = validate_rows(raw, FREDObservation, source="test")
        assert len(valid) == 2
        assert stats.valid_rows == 2
        assert stats.invalid_rows == 0

    def test_mixed_valid_invalid(self):
        raw = [
            {"date": "2024-01-02", "value": "13.50"},
            {"date": "bad-date", "value": "abc"},
            {"date": "2024-01-03", "value": "14.20"},
        ]
        valid, stats = validate_rows(raw, FREDObservation, source="test")
        assert len(valid) == 2
        assert stats.valid_rows == 2
        assert stats.invalid_rows == 1
        assert len(stats.error_details) == 1
        assert "Row 1" in stats.error_details[0]

    def test_all_invalid(self):
        raw = [
            {"date": "bad", "value": "abc"},
            {"date": "nope", "value": "xyz"},
        ]
        valid, stats = validate_rows(raw, FREDObservation, source="test")
        assert len(valid) == 0
        assert stats.invalid_rows == 2

    def test_empty_input(self):
        valid, stats = validate_rows([], FREDObservation, source="test")
        assert len(valid) == 0
        assert stats.total_rows == 0
        assert stats.failure_rate == 0.0

    def test_from_raw_mode(self):
        raw = [
            [1700000000000, "42000", "43000", "41000", "42500", "1234"],
            [1700086400000, "42500", "44000", "42000", "43500", "2345"],
        ]
        valid, stats = validate_rows(
            raw,
            BinanceKline,
            source="test",
            from_raw=True,
        )
        assert len(valid) == 2
        assert stats.valid_rows == 2

    def test_from_raw_with_kwargs(self):
        raw = [
            {"time": "2024-01-02T00:00:00Z", "AdrActCnt": "999"},
            {"time": "2024-01-03T00:00:00Z", "AdrActCnt": "1000"},
        ]
        valid, stats = validate_rows(
            raw,
            CoinMetricsRow,
            source="test",
            from_raw=True,
            from_raw_kwargs={"metric_key": "AdrActCnt"},
        )
        assert len(valid) == 2
        assert valid[0].metric_value == "999"

    def test_high_failure_rate_logs_error(self, caplog):
        """When > 10% of rows fail, an ERROR should be logged."""
        raw = [
            {"date": "bad", "value": "abc"},
            {"date": "bad2", "value": "xyz"},
            {"date": "2024-01-02", "value": "10.0"},
        ]
        with caplog.at_level(logging.ERROR, logger="sibyl.domains.crypto.data.validation"):
            valid, stats = validate_rows(
                raw,
                FREDObservation,
                source="test_high_fail",
            )
        assert stats.invalid_rows == 2
        assert stats.failure_rate > 0.10
        assert any("High validation failure rate" in r.message for r in caplog.records)

    def test_low_failure_rate_no_error(self, caplog):
        """When <= 10% of rows fail, no ERROR should be logged."""
        raw = [{"date": "2024-01-02", "value": "10.0"}] * 20 + [
            {"date": "bad", "value": "abc"},
        ]
        with caplog.at_level(logging.ERROR, logger="sibyl.domains.crypto.data.validation"):
            valid, stats = validate_rows(
                raw,
                FREDObservation,
                source="test_low_fail",
            )
        assert stats.invalid_rows == 1
        assert stats.failure_rate < 0.10
        error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(error_records) == 0

    def test_from_raw_mode_with_invalid_rows(self):
        """Invalid rows in from_raw mode are skipped gracefully."""
        raw = [
            [1700000000000, "42000", "43000", "41000", "42500", "1234"],
            "not_a_list",
            [1700086400000, "42500", "44000", "42000", "43500", "2345"],
        ]
        valid, stats = validate_rows(
            raw,
            BinanceKline,
            source="test",
            from_raw=True,
        )
        assert len(valid) == 2
        assert stats.invalid_rows == 1
