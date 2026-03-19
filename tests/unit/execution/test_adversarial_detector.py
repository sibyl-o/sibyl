"""Tests for AdversarialDetector — pump-and-dump, herding, impact caps, jitter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.execution.adversarial_detector import (
    AdversarialDetector,
    TradeWithExit,
)


@pytest.fixture
def detector() -> AdversarialDetector:
    return AdversarialDetector(
        rapid_exit_hours=2.0,
        pump_threshold=0.30,
        herd_window_seconds=60.0,
        herd_min_leaders=5,
        max_impact_fraction=0.20,
        jitter_min_s=1.0,
        jitter_max_s=5.0,
    )


# ── Pump and dump detection ───────────────────────────────────────


class TestPumpAndDump:
    def test_insufficient_data(self, detector: AdversarialDetector) -> None:
        """< 5 trades → always return 0."""
        detector.record_entry("0x1", "tok1", "BUY", 50)
        assert detector.check_pump_and_dump("0x1") == 0.0

    def test_no_exits(self, detector: AdversarialDetector) -> None:
        """All entries, no exits → 0."""
        for i in range(10):
            detector.record_entry("0x1", f"tok{i}", "BUY", 50)
        assert detector.check_pump_and_dump("0x1") == 0.0

    def test_clean_leader(self, detector: AdversarialDetector) -> None:
        """Normal leader holds positions for > 2h."""
        now = datetime.now(UTC)
        for i in range(6):
            entry_time = now - timedelta(hours=24 + i)
            exit_time = now - timedelta(hours=20 + i)  # held for 4h
            detector.record_entry("0x1", f"tok{i}", "BUY", 50, entry_time)
            detector.record_exit("0x1", f"tok{i}", 55, exit_time)
        score = detector.check_pump_and_dump("0x1")
        assert score == 0.0  # no rapid exits (> 2h hold)

    def test_pump_and_dump_detected(self, detector: AdversarialDetector) -> None:
        """Leader rapidly exits at profit > 30% of the time."""
        now = datetime.now(UTC)
        for i in range(6):
            entry_time = now - timedelta(hours=10 + i)
            exit_time = entry_time + timedelta(minutes=30)  # 30min hold
            detector.record_entry("0x1", f"tok{i}", "BUY", 40, entry_time)
            detector.record_exit("0x1", f"tok{i}", 60, exit_time)  # profit
        score = detector.check_pump_and_dump("0x1")
        assert score > 0.30
        assert detector.is_pump_and_dump("0x1") is True

    def test_rapid_exit_at_loss_not_flagged(self, detector: AdversarialDetector) -> None:
        """Rapid exit at a loss is stop-loss, not pump-and-dump."""
        now = datetime.now(UTC)
        for i in range(6):
            entry_time = now - timedelta(hours=10 + i)
            exit_time = entry_time + timedelta(minutes=30)
            detector.record_entry("0x1", f"tok{i}", "BUY", 60, entry_time)
            detector.record_exit("0x1", f"tok{i}", 40, exit_time)  # loss
        score = detector.check_pump_and_dump("0x1")
        assert score == 0.0

    def test_sell_side_pump(self, detector: AdversarialDetector) -> None:
        """Pump-and-dump on SELL side: exit at lower price."""
        now = datetime.now(UTC)
        for i in range(6):
            entry_time = now - timedelta(hours=10 + i)
            exit_time = entry_time + timedelta(minutes=30)
            detector.record_entry("0x1", f"tok{i}", "SELL", 60, entry_time)
            detector.record_exit("0x1", f"tok{i}", 40, exit_time)  # profit for SELL
        score = detector.check_pump_and_dump("0x1")
        assert score > 0.30

    def test_mixed_wallets(self, detector: AdversarialDetector) -> None:
        """Pump-and-dump score is per-wallet."""
        now = datetime.now(UTC)
        # Wallet 1: clean
        for i in range(6):
            detector.record_entry("0x1", f"tok{i}", "BUY", 50, now - timedelta(hours=24 + i))
        # Wallet 2: pump-and-dump
        for i in range(6):
            entry_time = now - timedelta(hours=10 + i)
            exit_time = entry_time + timedelta(minutes=30)
            detector.record_entry("0x2", f"tok{i}", "BUY", 40, entry_time)
            detector.record_exit("0x2", f"tok{i}", 60, exit_time)

        assert detector.check_pump_and_dump("0x1") == 0.0
        assert detector.check_pump_and_dump("0x2") > 0.30


# ── Herding velocity ─────────────────────────────────────────────


class TestHerdingVelocity:
    def test_no_herding(self, detector: AdversarialDetector) -> None:
        """< 5 leaders in same market → no penalty."""
        now = datetime.now(UTC)
        signals = [
            {"token_id": "tok1", "detected_at": (now + timedelta(seconds=i)).isoformat()}
            for i in range(3)
        ]
        penalties = detector.check_herding_velocity(signals)
        assert penalties.get("tok1", 1.0) == 1.0

    def test_herding_detected(self, detector: AdversarialDetector) -> None:
        """5+ leaders within 60s → penalty applied."""
        now = datetime.now(UTC)
        signals = [
            {"token_id": "tok1", "detected_at": (now + timedelta(seconds=i * 10)).isoformat()}
            for i in range(7)
        ]
        penalties = detector.check_herding_velocity(signals)
        assert penalties["tok1"] < 1.0

    def test_spread_out_no_herding(self, detector: AdversarialDetector) -> None:
        """5 leaders but spread over hours → no herding."""
        now = datetime.now(UTC)
        signals = [
            {"token_id": "tok1", "detected_at": (now + timedelta(hours=i)).isoformat()}
            for i in range(5)
        ]
        penalties = detector.check_herding_velocity(signals)
        assert penalties["tok1"] == 1.0

    def test_different_markets_independent(self, detector: AdversarialDetector) -> None:
        """Different token_ids are tracked independently."""
        now = datetime.now(UTC)
        signals = [
            {"token_id": "tok1", "detected_at": now.isoformat()},
            {"token_id": "tok2", "detected_at": now.isoformat()},
        ]
        penalties = detector.check_herding_velocity(signals)
        assert penalties.get("tok1", 1.0) == 1.0
        assert penalties.get("tok2", 1.0) == 1.0

    def test_empty_signals(self, detector: AdversarialDetector) -> None:
        penalties = detector.check_herding_velocity([])
        assert penalties == {}

    def test_missing_fields(self, detector: AdversarialDetector) -> None:
        """Signals without token_id should be skipped."""
        signals = [{"detected_at": datetime.now(UTC).isoformat()}]
        penalties = detector.check_herding_velocity(signals)
        assert penalties == {}


# ── Market impact cap ─────────────────────────────────────────────


class TestMarketImpactCap:
    def test_below_cap(self, detector: AdversarialDetector) -> None:
        """Desired quantity below 20% of liquidity → unchanged."""
        result = detector.cap_for_impact(desired_quantity=5, visible_liquidity=100)
        assert result == 5

    def test_above_cap(self, detector: AdversarialDetector) -> None:
        """Desired quantity above 20% of liquidity → capped."""
        result = detector.cap_for_impact(desired_quantity=50, visible_liquidity=100)
        assert result == 20

    def test_zero_liquidity(self, detector: AdversarialDetector) -> None:
        """Zero liquidity → minimum order of 1."""
        result = detector.cap_for_impact(desired_quantity=10, visible_liquidity=0)
        assert result == 1

    def test_exact_cap(self, detector: AdversarialDetector) -> None:
        """Desired quantity exactly at 20% → unchanged."""
        result = detector.cap_for_impact(desired_quantity=20, visible_liquidity=100)
        assert result == 20

    def test_minimum_one(self, detector: AdversarialDetector) -> None:
        """Very low liquidity → at least 1."""
        result = detector.cap_for_impact(desired_quantity=1, visible_liquidity=3)
        assert result >= 1


# ── Execution jitter ──────────────────────────────────────────────


class TestExecutionJitter:
    def test_jitter_range(self, detector: AdversarialDetector) -> None:
        """Jitter should be in [min, max] range."""
        for _ in range(20):
            jitter = detector.get_jitter_seconds()
            assert 1.0 <= jitter <= 5.0

    def test_jitter_randomness(self, detector: AdversarialDetector) -> None:
        """Multiple calls should give different values (probabilistic)."""
        jitters = {detector.get_jitter_seconds() for _ in range(10)}
        assert len(jitters) > 1  # at least 2 different values


# ── Cleanup ───────────────────────────────────────────────────────


class TestCleanup:
    def test_cleanup_old_history(self, detector: AdversarialDetector) -> None:
        now = datetime.now(UTC)
        # Add old trade
        detector.record_entry("0x1", "old", "BUY", 50, now - timedelta(days=60))
        # Add recent trade
        detector.record_entry("0x1", "new", "BUY", 50, now - timedelta(days=1))

        removed = detector.cleanup_old_history(days=30)
        assert removed == 1
        assert len(detector._trade_history) == 1

    def test_cleanup_nothing_to_remove(self, detector: AdversarialDetector) -> None:
        now = datetime.now(UTC)
        detector.record_entry("0x1", "new", "BUY", 50, now - timedelta(days=1))
        removed = detector.cleanup_old_history(days=30)
        assert removed == 0
