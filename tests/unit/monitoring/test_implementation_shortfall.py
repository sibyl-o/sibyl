"""Tests for implementation shortfall tracker.

Covers the Benchmark → FillRecord → ShortfallResult pipeline, the
decomposition into delay + impact, aggregation statistics, persistence,
and the TradeLogger benchmark event integration.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.implementation_shortfall import (
    Benchmark,
    FillRecord,
    ImplementationShortfallTracker,
    ShortfallResult,
    ShortfallStats,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tracker() -> ImplementationShortfallTracker:
    return ImplementationShortfallTracker()


def _bm(
    mid: int = 50,
    bid: int = 48,
    ask: int = 52,
    spread: int = 4,
    t: float = 1000.0,
) -> Benchmark:
    """Convenience helper to build a benchmark."""
    return Benchmark(
        signal_time=t,
        mid_price_cents=mid,
        best_bid_cents=bid,
        best_ask_cents=ask,
        spread_cents=spread,
    )


def _fill(
    price: int = 52,
    qty: int = 10,
    side: str = "buy",
    cid: str = "KXBTC-UP-50K",
    t: float = 1001.0,
) -> FillRecord:
    """Convenience helper to build a fill record."""
    return FillRecord(
        fill_time=t,
        fill_price_cents=price,
        quantity=qty,
        side=side,
        contract_id=cid,
    )


# ---------------------------------------------------------------------------
# Basic shortfall computation
# ---------------------------------------------------------------------------


class TestBasicShortfall:
    """Core shortfall calculation tests."""

    def test_basic_shortfall_buy(self, tracker: ImplementationShortfallTracker) -> None:
        """Buy at 52 vs signal mid=50 => positive total shortfall."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4))
        result = tracker.record_fill("C1", _fill(price=52, side="buy", cid="C1"))

        assert result is not None
        # total = (52-50)/50 * 10000 = 400 bps
        assert result.total_bps == pytest.approx(400.0)
        assert result.side == "buy"
        assert result.contract_id == "C1"

    def test_basic_shortfall_sell(self, tracker: ImplementationShortfallTracker) -> None:
        """Sell at 48 vs signal mid=50 => positive total shortfall (got less)."""
        tracker.record_benchmark("C2", "sell", _bm(mid=50, spread=4))
        result = tracker.record_fill("C2", _fill(price=48, side="sell", cid="C2"))

        assert result is not None
        # total = (50-48)/50 * 10000 = 400 bps
        assert result.total_bps == pytest.approx(400.0)
        assert result.side == "sell"

    def test_buy_cheaper_than_mid(self, tracker: ImplementationShortfallTracker) -> None:
        """Buy at 48 vs mid=50 => negative shortfall (price improvement)."""
        tracker.record_benchmark("C3", "buy", _bm(mid=50, spread=4))
        result = tracker.record_fill("C3", _fill(price=48, side="buy", cid="C3"))

        assert result is not None
        # total = (48-50)/50 * 10000 = -400 bps
        assert result.total_bps == pytest.approx(-400.0)

    def test_sell_above_mid(self, tracker: ImplementationShortfallTracker) -> None:
        """Sell at 52 vs mid=50 => negative shortfall (favorable fill)."""
        tracker.record_benchmark("C4", "sell", _bm(mid=50, spread=4))
        result = tracker.record_fill("C4", _fill(price=52, side="sell", cid="C4"))

        assert result is not None
        # total = (50-52)/50 * 10000 = -400 bps
        assert result.total_bps == pytest.approx(-400.0)


# ---------------------------------------------------------------------------
# Decomposition: delay + impact
# ---------------------------------------------------------------------------


class TestDecomposition:
    """Verify delay/impact decomposition."""

    def test_delay_cost_calculation(self, tracker: ImplementationShortfallTracker) -> None:
        """Delay cost = half-spread in bps."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4))
        result = tracker.record_fill("C1", _fill(price=52, side="buy", cid="C1"))

        assert result is not None
        # delay = (spread/2)/mid * 10000 = (2/50) * 10000 = 400 bps
        assert result.delay_bps == pytest.approx(400.0)

    def test_impact_cost_calculation(self, tracker: ImplementationShortfallTracker) -> None:
        """Impact = total - delay. Fill worse than half-spread."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4))
        # Fill at 54 (beyond the ask at 52)
        result = tracker.record_fill("C1", _fill(price=54, side="buy", cid="C1"))

        assert result is not None
        # total = (54-50)/50 * 10000 = 800 bps
        # delay = (4/2)/50 * 10000 = 400 bps
        # impact = 800 - 400 = 400 bps
        assert result.impact_bps == pytest.approx(400.0)

    def test_total_is_sum(self, tracker: ImplementationShortfallTracker) -> None:
        """total_bps = delay_bps + impact_bps (identity)."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=6))
        result = tracker.record_fill("C1", _fill(price=55, side="buy", cid="C1"))

        assert result is not None
        assert result.total_bps == pytest.approx(result.delay_bps + result.impact_bps)

    def test_negative_impact(self, tracker: ImplementationShortfallTracker) -> None:
        """Fill at mid => total=0, impact = -delay (price improvement absorbed spread)."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4))
        result = tracker.record_fill("C1", _fill(price=50, side="buy", cid="C1"))

        assert result is not None
        assert result.total_bps == pytest.approx(0.0)
        assert result.delay_bps == pytest.approx(400.0)
        assert result.impact_bps == pytest.approx(-400.0)

    def test_zero_spread(self, tracker: ImplementationShortfallTracker) -> None:
        """Zero spread => delay=0, impact=total."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=0))
        result = tracker.record_fill("C1", _fill(price=52, side="buy", cid="C1"))

        assert result is not None
        assert result.delay_bps == pytest.approx(0.0)
        assert result.impact_bps == result.total_bps


# ---------------------------------------------------------------------------
# Delay seconds
# ---------------------------------------------------------------------------


class TestDelaySeconds:
    """Verify fill latency measurement."""

    def test_delay_seconds(self, tracker: ImplementationShortfallTracker) -> None:
        """Fill 1.5s after signal."""
        bm = _bm(t=1000.0)
        fill = _fill(t=1001.5, cid="C1")
        tracker.record_benchmark("C1", "buy", bm)
        result = tracker.record_fill("C1", fill)

        assert result is not None
        assert result.delay_seconds == pytest.approx(1.5)

    def test_zero_delay(self, tracker: ImplementationShortfallTracker) -> None:
        """Instant fill (fill_time == signal_time)."""
        bm = _bm(t=1000.0)
        fill = _fill(t=1000.0, cid="C1")
        tracker.record_benchmark("C1", "buy", bm)
        result = tracker.record_fill("C1", fill)

        assert result is not None
        assert result.delay_seconds == pytest.approx(0.0)

    def test_large_delay(self, tracker: ImplementationShortfallTracker) -> None:
        """60-second delay scenario."""
        bm = _bm(t=1000.0)
        fill = _fill(t=1060.0, cid="C1")
        tracker.record_benchmark("C1", "buy", bm)
        result = tracker.record_fill("C1", fill)

        assert result is not None
        assert result.delay_seconds == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Guard rails and boundary conditions."""

    def test_no_benchmark_no_crash(self, tracker: ImplementationShortfallTracker) -> None:
        """Fill without prior benchmark => None, no crash."""
        result = tracker.record_fill("UNKNOWN", _fill(cid="UNKNOWN"))
        assert result is None

    def test_zero_mid_price(self, tracker: ImplementationShortfallTracker) -> None:
        """Zero mid price => None (division guard)."""
        tracker.record_benchmark("C1", "buy", _bm(mid=0, spread=0))
        result = tracker.record_fill("C1", _fill(price=50, cid="C1"))
        assert result is None

    def test_exact_mid_fill_buy(self, tracker: ImplementationShortfallTracker) -> None:
        """Fill at exactly mid => total=0."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4))
        result = tracker.record_fill("C1", _fill(price=50, cid="C1"))

        assert result is not None
        assert result.total_bps == pytest.approx(0.0)

    def test_one_cent_mid(self, tracker: ImplementationShortfallTracker) -> None:
        """1-cent mid price (extreme low probability contract)."""
        tracker.record_benchmark("C1", "buy", _bm(mid=1, bid=1, ask=2, spread=1))
        result = tracker.record_fill("C1", _fill(price=2, cid="C1"))

        assert result is not None
        # total = (2-1)/1 * 10000 = 10000 bps
        assert result.total_bps == pytest.approx(10_000.0)

    def test_99_cent_mid(self, tracker: ImplementationShortfallTracker) -> None:
        """99-cent mid (near-certainty contract)."""
        tracker.record_benchmark("C1", "sell", _bm(mid=99, bid=98, ask=99, spread=1))
        result = tracker.record_fill("C1", _fill(price=98, side="sell", cid="C1"))

        assert result is not None
        # total = (99-98)/99 * 10000 ~ 101 bps
        assert result.total_bps == pytest.approx(10_000.0 / 99)

    def test_large_spread(self, tracker: ImplementationShortfallTracker) -> None:
        """Large spread (20-cent, illiquid market)."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, bid=40, ask=60, spread=20))
        result = tracker.record_fill("C1", _fill(price=55, cid="C1"))

        assert result is not None
        # total = (55-50)/50 * 10000 = 1000 bps
        # delay = (20/2)/50 * 10000 = 2000 bps
        assert result.total_bps == pytest.approx(1_000.0)
        assert result.delay_bps == pytest.approx(2_000.0)
        # impact is negative (filled better than half-spread would imply)
        assert result.impact_bps == pytest.approx(-1_000.0)

    def test_benchmark_consumed_after_fill(
        self,
        tracker: ImplementationShortfallTracker,
    ) -> None:
        """After fill, the pending benchmark is consumed (popped)."""
        tracker.record_benchmark("C1", "buy", _bm())
        result1 = tracker.record_fill("C1", _fill(cid="C1"))
        assert result1 is not None

        # Second fill for same contract => None (benchmark already consumed)
        result2 = tracker.record_fill("C1", _fill(cid="C1"))
        assert result2 is None

    def test_overwrite_benchmark(
        self,
        tracker: ImplementationShortfallTracker,
    ) -> None:
        """Recording a new benchmark for same contract replaces the old one."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4))
        tracker.record_benchmark("C1", "buy", _bm(mid=60, spread=2))

        result = tracker.record_fill("C1", _fill(price=62, cid="C1"))
        assert result is not None
        # Uses the second benchmark: total = (62-60)/60 * 10000 ~ 333 bps
        assert result.total_bps == pytest.approx((62 - 60) / 60 * 10_000)

    def test_multiple_contracts_independent(
        self,
        tracker: ImplementationShortfallTracker,
    ) -> None:
        """Multiple contracts tracked independently."""
        tracker.record_benchmark("A", "buy", _bm(mid=50))
        tracker.record_benchmark("B", "sell", _bm(mid=40))

        ra = tracker.record_fill("A", _fill(price=52, cid="A"))
        rb = tracker.record_fill("B", _fill(price=38, side="sell", cid="B"))

        assert ra is not None
        assert rb is not None
        assert ra.contract_id == "A"
        assert rb.contract_id == "B"
        assert ra.side == "buy"
        assert rb.side == "sell"


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


class TestStats:
    """Aggregate statistics."""

    def test_stats_empty(self, tracker: ImplementationShortfallTracker) -> None:
        """Empty tracker => all zeros."""
        stats = tracker.get_stats()
        assert stats.n_fills == 0
        assert stats.mean_total_bps == 0.0
        assert stats.mean_delay_seconds == 0.0
        assert stats.mean_impact_bps == 0.0

    def test_stats_single_fill(self, tracker: ImplementationShortfallTracker) -> None:
        """Single fill => stats equal to that fill."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4, t=1000.0))
        tracker.record_fill("C1", _fill(price=52, cid="C1", t=1002.0))

        stats = tracker.get_stats()
        assert stats.n_fills == 1
        assert stats.mean_total_bps == pytest.approx(400.0)
        assert stats.mean_delay_seconds == pytest.approx(2.0)

    def test_stats_aggregation(self, tracker: ImplementationShortfallTracker) -> None:
        """Multiple fills => correct mean."""
        # Fill 1: total=400 bps, delay=2s
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4, t=1000.0))
        tracker.record_fill("C1", _fill(price=52, cid="C1", t=1002.0))

        # Fill 2: total=200 bps, delay=1s
        tracker.record_benchmark("C2", "buy", _bm(mid=50, spread=4, t=2000.0))
        tracker.record_fill("C2", _fill(price=51, cid="C2", t=2001.0))

        stats = tracker.get_stats()
        assert stats.n_fills == 2
        assert stats.mean_total_bps == pytest.approx(300.0)  # (400+200)/2
        assert stats.mean_delay_seconds == pytest.approx(1.5)  # (2+1)/2

    def test_get_history_is_copy(self, tracker: ImplementationShortfallTracker) -> None:
        """get_history returns a copy, not internal list."""
        tracker.record_benchmark("C1", "buy", _bm())
        tracker.record_fill("C1", _fill(cid="C1"))

        hist = tracker.get_history()
        hist.clear()

        assert len(tracker.get_history()) == 1


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save/load round-trip tests."""

    def test_save_load_round_trip(
        self,
        tracker: ImplementationShortfallTracker,
        tmp_path: Path,
    ) -> None:
        """History survives JSON save + load."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4, t=1000.0))
        tracker.record_fill("C1", _fill(price=52, cid="C1", t=1001.0))
        tracker.record_benchmark("C2", "sell", _bm(mid=40, spread=2, t=2000.0))
        tracker.record_fill("C2", _fill(price=38, side="sell", cid="C2", t=2001.5))

        path = str(tmp_path / "shortfall.json")
        tracker.save(path)

        loaded = ImplementationShortfallTracker()
        loaded.load(path)

        assert len(loaded.get_history()) == 2
        stats = loaded.get_stats()
        assert stats.n_fills == 2
        assert stats.mean_delay_seconds == pytest.approx(
            tracker.get_stats().mean_delay_seconds,
        )
        assert stats.mean_total_bps == pytest.approx(
            tracker.get_stats().mean_total_bps,
        )

    def test_save_load_pending(
        self,
        tracker: ImplementationShortfallTracker,
        tmp_path: Path,
    ) -> None:
        """Pending benchmarks survive save + load."""
        tracker.record_benchmark("C1", "buy", _bm(mid=50, spread=4, t=1000.0))

        path = str(tmp_path / "shortfall.json")
        tracker.save(path)

        loaded = ImplementationShortfallTracker()
        loaded.load(path)

        # The pending benchmark should be available
        result = loaded.record_fill("C1", _fill(price=52, cid="C1", t=1001.0))
        assert result is not None
        assert result.total_bps == pytest.approx(400.0)

    def test_load_nonexistent_file(
        self,
        tracker: ImplementationShortfallTracker,
        tmp_path: Path,
    ) -> None:
        """Loading a missing file silently does nothing."""
        tracker.load(str(tmp_path / "does_not_exist.json"))
        assert tracker.get_stats().n_fills == 0

    def test_save_creates_parent_dirs(
        self,
        tracker: ImplementationShortfallTracker,
        tmp_path: Path,
    ) -> None:
        """Save creates parent directories if needed."""
        tracker.record_benchmark("C1", "buy", _bm())
        tracker.record_fill("C1", _fill(cid="C1"))

        path = str(tmp_path / "nested" / "dir" / "shortfall.json")
        tracker.save(path)
        assert Path(path).is_file()

    def test_save_empty_tracker(
        self,
        tracker: ImplementationShortfallTracker,
        tmp_path: Path,
    ) -> None:
        """Saving an empty tracker produces valid JSON."""
        path = str(tmp_path / "empty.json")
        tracker.save(path)

        data = json.loads(Path(path).read_text())
        assert data["history"] == []
        assert data["pending"] == {}


# ---------------------------------------------------------------------------
# TradeLogger integration
# ---------------------------------------------------------------------------


class TestTradeLoggerBenchmark:
    """Verify TradeLogger.log_benchmark() emits correct JSONL events."""

    def test_logger_benchmark_event(self, tmp_path: Path) -> None:
        """log_benchmark writes a JSONL line with event=benchmark."""
        from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig

        cfg = TradeLoggerConfig(log_dir=str(tmp_path))
        logger = TradeLogger(cfg)
        logger.log_benchmark(
            contract_id="KXBTC-UP-50K",
            side="buy",
            mid_price_cents=50,
            best_bid_cents=48,
            best_ask_cents=52,
            spread_cents=4,
            signal_time=1000.0,
        )

        log_file = tmp_path / "trades.jsonl"
        assert log_file.exists()
        line = log_file.read_text().strip()
        entry = json.loads(line)

        assert entry["event"] == "benchmark"
        assert entry["data"]["contract_id"] == "KXBTC-UP-50K"
        assert entry["data"]["side"] == "buy"
        assert entry["data"]["mid_price_cents"] == 50
        assert entry["data"]["best_bid_cents"] == 48
        assert entry["data"]["best_ask_cents"] == 52
        assert entry["data"]["spread_cents"] == 4
        assert entry["data"]["signal_time"] == 1000.0

    def test_logger_benchmark_no_signal_time(self, tmp_path: Path) -> None:
        """log_benchmark without signal_time omits it from the record."""
        from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig

        cfg = TradeLoggerConfig(log_dir=str(tmp_path))
        logger = TradeLogger(cfg)
        logger.log_benchmark(
            contract_id="C1",
            side="sell",
            mid_price_cents=50,
            best_bid_cents=48,
            best_ask_cents=52,
            spread_cents=4,
        )

        log_file = tmp_path / "trades.jsonl"
        line = log_file.read_text().strip()
        entry = json.loads(line)

        assert "signal_time" not in entry["data"]
        assert entry["data"]["side"] == "sell"


# ---------------------------------------------------------------------------
# Data class construction
# ---------------------------------------------------------------------------


class TestDataClasses:
    """Verify frozen dataclass behavior."""

    def test_benchmark_immutable(self) -> None:
        bm = _bm()
        with pytest.raises(AttributeError):
            bm.mid_price_cents = 99  # type: ignore[misc]

    def test_fill_record_immutable(self) -> None:
        fill = _fill()
        with pytest.raises(AttributeError):
            fill.fill_price_cents = 99  # type: ignore[misc]

    def test_shortfall_result_immutable(self) -> None:
        r = ShortfallResult(
            delay_bps=100.0,
            impact_bps=50.0,
            total_bps=150.0,
            delay_seconds=1.0,
            contract_id="C1",
            side="buy",
        )
        with pytest.raises(AttributeError):
            r.total_bps = 999.0  # type: ignore[misc]

    def test_shortfall_stats_mutable(self) -> None:
        """ShortfallStats is a regular (mutable) dataclass."""
        s = ShortfallStats(
            mean_total_bps=100.0,
            mean_delay_seconds=1.0,
            mean_impact_bps=50.0,
            n_fills=5,
        )
        s.n_fills = 10
        assert s.n_fills == 10
