"""Tests for ThresholdArbScanner — monotonicity violation detection."""

from __future__ import annotations

import pytest

from sibyl.domains.weather.market_scanner import WeatherScanResult
from sibyl.domains.weather.threshold_arb import ThresholdArbScanner


def _make_result(
    city: str = "CHI",
    date: str = "2026-01-15",
    ctype: str = "daily_high",
    threshold: int = 35,
    yes_bid: int = 50,
    yes_ask: int = 52,
    ticker: str = "",
) -> WeatherScanResult:
    return WeatherScanResult(
        ticker=ticker or f"KXHIGH-26JAN15-{city}-T{threshold}",
        title=f"High > {threshold}",
        city=city,
        target_date=date,
        threshold=threshold,
        contract_type=ctype,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
    )


class TestMonotonicOK:
    """No violations when prices are monotonically correct."""

    def test_high_decreasing(self) -> None:
        """P(high>30)=60, P(high>35)=50, P(high>40)=35 — correct order."""
        results = [
            _make_result(threshold=30, yes_bid=59, yes_ask=61),
            _make_result(threshold=35, yes_bid=49, yes_ask=51),
            _make_result(threshold=40, yes_bid=34, yes_ask=36),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 0

    def test_low_increasing(self) -> None:
        """P(low<20)=30, P(low<25)=50, P(low<30)=70 — correct order."""
        results = [
            _make_result(ctype="daily_low", threshold=20, yes_bid=29, yes_ask=31),
            _make_result(ctype="daily_low", threshold=25, yes_bid=49, yes_ask=51),
            _make_result(ctype="daily_low", threshold=30, yes_bid=69, yes_ask=71),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 0

    def test_single_contract_no_arb(self) -> None:
        """Single contract = nothing to compare."""
        results = [_make_result(threshold=35)]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 0


class TestSingleViolation:
    def test_high_violation(self) -> None:
        """P(high>35)=55c but P(high>40)=60c — violation!"""
        results = [
            _make_result(threshold=35, yes_bid=54, yes_ask=56),
            _make_result(threshold=40, yes_bid=59, yes_ask=61),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 1
        assert arbs[0].low_threshold == 35
        assert arbs[0].high_threshold == 40
        assert arbs[0].edge_cents == 5

    def test_low_violation(self) -> None:
        """P(low<25)=50c but P(low<30)=45c — violation!"""
        results = [
            _make_result(ctype="daily_low", threshold=25, yes_bid=49, yes_ask=51),
            _make_result(ctype="daily_low", threshold=30, yes_bid=44, yes_ask=46),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 1
        assert arbs[0].edge_cents == 5


class TestMultipleViolations:
    def test_multiple_violations(self) -> None:
        """Two violations in the same ladder."""
        results = [
            _make_result(threshold=30, yes_bid=40, yes_ask=42),  # mid=41
            _make_result(threshold=35, yes_bid=48, yes_ask=50),  # mid=49, > 41
            _make_result(threshold=40, yes_bid=55, yes_ask=57),  # mid=56, > 49
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 2

    def test_different_cities_independent(self) -> None:
        """Violations in different cities are independent."""
        results = [
            _make_result(city="CHI", threshold=30, yes_bid=40, yes_ask=42),
            _make_result(city="CHI", threshold=35, yes_bid=48, yes_ask=50),
            _make_result(city="NYC", threshold=30, yes_bid=60, yes_ask=62),
            _make_result(city="NYC", threshold=35, yes_bid=50, yes_ask=52),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        # Only CHI has a violation
        assert len(arbs) == 1
        assert arbs[0].city == "CHI"

    def test_different_types_independent(self) -> None:
        """Violations grouped by contract type."""
        results = [
            _make_result(ctype="daily_high", threshold=30, yes_bid=40, yes_ask=42),
            _make_result(ctype="daily_high", threshold=35, yes_bid=48, yes_ask=50),
            _make_result(ctype="daily_low", threshold=20, yes_bid=30, yes_ask=32),
            _make_result(ctype="daily_low", threshold=25, yes_bid=50, yes_ask=52),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        # Only daily_high has a violation
        assert len(arbs) == 1
        assert arbs[0].contract_type == "daily_high"


class TestEdgeCases:
    def test_min_edge_filter(self) -> None:
        """Violations below min_edge_cents are filtered."""
        results = [
            _make_result(threshold=30, yes_bid=50, yes_ask=52),
            _make_result(threshold=35, yes_bid=51, yes_ask=53),  # 1c violation
        ]
        scanner = ThresholdArbScanner(min_edge_cents=2)
        arbs = scanner.scan(results)
        assert len(arbs) == 0

    def test_no_bid_ask_skipped(self) -> None:
        """Contracts without bid/ask are skipped."""
        results = [
            _make_result(threshold=30, yes_bid=None, yes_ask=None),
            _make_result(threshold=35, yes_bid=50, yes_ask=52),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 0

    def test_equal_prices_no_violation(self) -> None:
        """Equal prices are not a violation."""
        results = [
            _make_result(threshold=30, yes_bid=50, yes_ask=50),
            _make_result(threshold=35, yes_bid=50, yes_ask=50),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 0

    def test_precip_violation(self) -> None:
        """Precipitation thresholds should also be monotonically decreasing."""
        results = [
            _make_result(ctype="precipitation", threshold=0.5, yes_bid=40, yes_ask=42),
            _make_result(ctype="precipitation", threshold=1.0, yes_bid=48, yes_ask=50),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 1

    def test_ticker_preserved(self) -> None:
        """Tickers from scan results carried through to arb opportunity."""
        results = [
            _make_result(threshold=30, yes_bid=40, yes_ask=42, ticker="KXHIGH-A"),
            _make_result(threshold=35, yes_bid=48, yes_ask=50, ticker="KXHIGH-B"),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert arbs[0].low_ticker == "KXHIGH-A"
        assert arbs[0].high_ticker == "KXHIGH-B"

    def test_empty_results(self) -> None:
        scanner = ThresholdArbScanner()
        arbs = scanner.scan([])
        assert len(arbs) == 0
