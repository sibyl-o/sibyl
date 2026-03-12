"""Tests for FragmentationTracker — cross-platform price divergence tracking."""

from __future__ import annotations

import time

import pytest

from sibyl.execution.fragmentation_tracker import (
    FragmentationRecord,
    FragmentationTracker,
)


def _make_record(
    contract_id: str = "BTC-90K",
    price_a: int = 55,
    price_b: int = 53,
    spread_bps: float = 370.0,
    ts: float | None = None,
) -> FragmentationRecord:
    return FragmentationRecord(
        contract_id=contract_id,
        matched_id="poly-btc-90k",
        exchange_a="kalshi",
        exchange_b="polymarket",
        price_a=price_a,
        price_b=price_b,
        spread_bps=spread_bps,
        timestamp=ts or time.monotonic(),
    )


# ---- Init ----


class TestInit:
    def test_defaults(self) -> None:
        t = FragmentationTracker()
        assert t._window_size == 100
        assert t._alert_threshold_bps == 200.0
        assert t.contract_ids() == []

    def test_custom_params(self) -> None:
        t = FragmentationTracker(window_size=50, alert_threshold_bps=100.0)
        assert t._window_size == 50
        assert t._alert_threshold_bps == 100.0

    def test_invalid_window_size(self) -> None:
        with pytest.raises(ValueError, match="window_size"):
            FragmentationTracker(window_size=0)

    def test_invalid_threshold(self) -> None:
        with pytest.raises(ValueError, match="alert_threshold_bps"):
            FragmentationTracker(alert_threshold_bps=-1.0)


# ---- Update ----


class TestUpdate:
    def test_single_update(self) -> None:
        t = FragmentationTracker()
        t.update(_make_record())
        assert t.contract_ids() == ["BTC-90K"]

    def test_multiple_contracts(self) -> None:
        t = FragmentationTracker()
        t.update(_make_record(contract_id="BTC"))
        t.update(_make_record(contract_id="ETH"))
        assert set(t.contract_ids()) == {"BTC", "ETH"}

    def test_window_eviction(self) -> None:
        t = FragmentationTracker(window_size=3)
        for i in range(5):
            t.update(_make_record(spread_bps=float(i * 100)))
        # Only last 3 records kept
        records = t._history["BTC-90K"]
        assert len(records) == 3
        assert records[0].spread_bps == 200.0  # 3rd record


# ---- Fragmentation ----


class TestGetFragmentation:
    def test_empty_returns_zero(self) -> None:
        t = FragmentationTracker()
        assert t.get_fragmentation("UNKNOWN") == 0.0

    def test_single_record(self) -> None:
        t = FragmentationTracker()
        t.update(_make_record(spread_bps=150.0))
        assert t.get_fragmentation("BTC-90K") == 150.0

    def test_rolling_mean(self) -> None:
        t = FragmentationTracker()
        t.update(_make_record(spread_bps=100.0))
        t.update(_make_record(spread_bps=200.0))
        t.update(_make_record(spread_bps=300.0))
        assert abs(t.get_fragmentation("BTC-90K") - 200.0) < 1e-10


# ---- Alert threshold ----


class TestIsFragmented:
    def test_below_threshold(self) -> None:
        t = FragmentationTracker(alert_threshold_bps=200.0)
        t.update(_make_record(spread_bps=100.0))
        assert not t.is_fragmented("BTC-90K")

    def test_above_threshold(self) -> None:
        t = FragmentationTracker(alert_threshold_bps=200.0)
        t.update(_make_record(spread_bps=300.0))
        assert t.is_fragmented("BTC-90K")

    def test_exactly_at_threshold(self) -> None:
        t = FragmentationTracker(alert_threshold_bps=200.0)
        t.update(_make_record(spread_bps=200.0))
        assert t.is_fragmented("BTC-90K")

    def test_unknown_contract(self) -> None:
        t = FragmentationTracker()
        assert not t.is_fragmented("UNKNOWN")


# ---- Routing signal ----


class TestGetRoutingSignal:
    def test_empty_returns_neutral(self) -> None:
        t = FragmentationTracker()
        assert t.get_routing_signal("UNKNOWN") == "neutral"

    def test_a_consistently_cheaper(self) -> None:
        t = FragmentationTracker()
        for _ in range(5):
            t.update(_make_record(price_a=50, price_b=55))
        assert t.get_routing_signal("BTC-90K") == "exchange_a"

    def test_b_consistently_cheaper(self) -> None:
        t = FragmentationTracker()
        for _ in range(5):
            t.update(_make_record(price_a=55, price_b=50))
        assert t.get_routing_signal("BTC-90K") == "exchange_b"

    def test_tied_returns_neutral(self) -> None:
        t = FragmentationTracker()
        t.update(_make_record(price_a=50, price_b=55))
        t.update(_make_record(price_a=55, price_b=50))
        assert t.get_routing_signal("BTC-90K") == "neutral"

    def test_equal_prices_neutral(self) -> None:
        t = FragmentationTracker()
        t.update(_make_record(price_a=50, price_b=50))
        assert t.get_routing_signal("BTC-90K") == "neutral"

    def test_routing_flips_with_window(self) -> None:
        t = FragmentationTracker(window_size=3)
        # Start with A cheaper
        t.update(_make_record(price_a=50, price_b=55))
        t.update(_make_record(price_a=50, price_b=55))
        assert t.get_routing_signal("BTC-90K") == "exchange_a"
        # Add 3 records with B cheaper → evicts old A-better records
        for _ in range(3):
            t.update(_make_record(price_a=55, price_b=50))
        assert t.get_routing_signal("BTC-90K") == "exchange_b"


# ---- Stats ----


class TestStats:
    def test_empty_stats(self) -> None:
        t = FragmentationTracker()
        s = t.stats
        assert s["tracked_contracts"] == 0
        assert s["total_records"] == 0
        assert s["fragmented_contracts"] == 0

    def test_stats_with_data(self) -> None:
        t = FragmentationTracker(alert_threshold_bps=200.0)
        t.update(_make_record(contract_id="A", spread_bps=300.0))
        t.update(_make_record(contract_id="B", spread_bps=100.0))
        t.update(_make_record(contract_id="A", spread_bps=250.0))
        s = t.stats
        assert s["tracked_contracts"] == 2
        assert s["total_records"] == 3
        assert s["fragmented_contracts"] == 1  # Only A
