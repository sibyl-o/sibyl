"""Tests for cross-exchange latency arbitrage detection."""

from __future__ import annotations

import pytest

from sibyl.execution.latency_arb import (
    DivergenceSignal,
    LatencyArbConfig,
    LatencyArbDetector,
)


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestConfigDefaults:
    """LatencyArbConfig ships sensible defaults."""

    def test_config_defaults(self) -> None:
        cfg = LatencyArbConfig()
        assert cfg.min_divergence_bps == 10.0
        assert cfg.max_latency_ms == 500.0
        assert cfg.cooldown_seconds == 5.0

    def test_negative_divergence_raises(self) -> None:
        with pytest.raises(ValueError, match="min_divergence_bps must be >= 0"):
            LatencyArbConfig(min_divergence_bps=-1.0)

    def test_zero_latency_raises(self) -> None:
        with pytest.raises(ValueError, match="max_latency_ms must be > 0"):
            LatencyArbConfig(max_latency_ms=0.0)

    def test_negative_cooldown_raises(self) -> None:
        with pytest.raises(ValueError, match="cooldown_seconds must be >= 0"):
            LatencyArbConfig(cooldown_seconds=-1.0)


# ---------------------------------------------------------------------------
# Single exchange — no signal
# ---------------------------------------------------------------------------


class TestSingleExchange:
    """A single exchange update can never produce a divergence signal."""

    def test_single_exchange_no_signal(self) -> None:
        detector = LatencyArbDetector()
        result = detector.update_price("kalshi", "BTC-UP", 55.0, ts=1000.0)
        assert result is None
        assert detector.signal_count == 0

    def test_same_exchange_twice_no_signal(self) -> None:
        """Updating the same exchange with new prices never diverges against itself."""
        detector = LatencyArbDetector()
        detector.update_price("kalshi", "BTC-UP", 50.0, ts=1000.0)
        result = detector.update_price("kalshi", "BTC-UP", 60.0, ts=1001.0)
        assert result is None
        assert detector.signal_count == 0


# ---------------------------------------------------------------------------
# Divergence detection
# ---------------------------------------------------------------------------


class TestDivergenceDetection:
    """Two exchanges with prices differing beyond the threshold fire a signal."""

    def test_divergence_detection(self) -> None:
        """Prices 50 vs 55 → mid=52.5, divergence = 5/52.5*10000 ≈ 952 bps."""
        cfg = LatencyArbConfig(min_divergence_bps=10.0, cooldown_seconds=0.0)
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        signal = detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.05)

        assert signal is not None
        assert isinstance(signal, DivergenceSignal)
        assert signal.contract_id == "BTC-UP"
        assert signal.divergence_bps == pytest.approx(
            abs(50.0 - 55.0) / 52.5 * 10_000, rel=1e-6
        )
        assert signal.actionable is True
        assert detector.signal_count == 1

    def test_no_signal_below_threshold(self) -> None:
        """Prices 50.00 vs 50.01 → divergence ≈ 2 bps, below 10 bps threshold."""
        cfg = LatencyArbConfig(min_divergence_bps=10.0, cooldown_seconds=0.0)
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.00, ts=100.0)
        signal = detector.update_price("polymarket", "BTC-UP", 50.01, ts=100.05)

        assert signal is None
        assert detector.signal_count == 0

    def test_signal_prices_match_sorted_exchanges(self) -> None:
        """price_a corresponds to the alphabetically-first exchange."""
        cfg = LatencyArbConfig(min_divergence_bps=1.0, cooldown_seconds=0.0)
        detector = LatencyArbDetector(cfg)

        # "kalshi" < "polymarket" alphabetically
        detector.update_price("polymarket", "BTC-UP", 60.0, ts=100.0)
        signal = detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.05)

        assert signal is not None
        assert signal.exchange_a == "kalshi"
        assert signal.exchange_b == "polymarket"
        assert signal.price_a == 50.0
        assert signal.price_b == 60.0


# ---------------------------------------------------------------------------
# Cooldown suppression
# ---------------------------------------------------------------------------


class TestCooldownSuppression:
    """Repeated signals within cooldown window are suppressed."""

    def test_cooldown_suppression(self) -> None:
        cfg = LatencyArbConfig(
            min_divergence_bps=10.0,
            cooldown_seconds=5.0,
        )
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        first = detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.05)
        assert first is not None

        # Second update within 5s cooldown — should be suppressed
        detector.update_price("kalshi", "BTC-UP", 49.0, ts=103.0)
        second = detector.update_price("polymarket", "BTC-UP", 56.0, ts=103.05)
        assert second is None
        assert detector.signal_count == 1  # only the first signal

    def test_signal_after_cooldown_expires(self) -> None:
        cfg = LatencyArbConfig(
            min_divergence_bps=10.0,
            cooldown_seconds=5.0,
        )
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        first = detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.05)
        assert first is not None

        # Kalshi update at 106.0 is >5s after first signal (100.05) so it
        # fires a new signal when compared against polymarket's stale quote.
        second = detector.update_price("kalshi", "BTC-UP", 49.0, ts=106.0)
        assert second is not None
        assert detector.signal_count == 2


# ---------------------------------------------------------------------------
# Latency too high → not actionable
# ---------------------------------------------------------------------------


class TestLatencyTooHigh:
    """Stale quotes produce non-actionable signals."""

    def test_latency_too_high(self) -> None:
        """Timestamps 2 seconds apart → 2000ms latency, exceeds 500ms max."""
        cfg = LatencyArbConfig(
            min_divergence_bps=10.0,
            max_latency_ms=500.0,
            cooldown_seconds=0.0,
        )
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        signal = detector.update_price("polymarket", "BTC-UP", 55.0, ts=102.0)

        assert signal is not None
        assert signal.latency_ms == pytest.approx(2000.0)
        assert signal.actionable is False

    def test_within_latency_is_actionable(self) -> None:
        """Timestamps 0.1s apart → 100ms latency, within 500ms max."""
        cfg = LatencyArbConfig(
            min_divergence_bps=10.0,
            max_latency_ms=500.0,
            cooldown_seconds=0.0,
        )
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        signal = detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.1)

        assert signal is not None
        assert signal.latency_ms == pytest.approx(100.0)
        assert signal.actionable is True


# ---------------------------------------------------------------------------
# Multiple contracts — independent tracking
# ---------------------------------------------------------------------------


class TestMultipleContracts:
    """Different contracts are tracked independently."""

    def test_multiple_contracts(self) -> None:
        cfg = LatencyArbConfig(min_divergence_bps=10.0, cooldown_seconds=0.0)
        detector = LatencyArbDetector(cfg)

        # Contract A — divergent
        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        sig_a = detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.05)

        # Contract B — divergent
        detector.update_price("kalshi", "ETH-DOWN", 30.0, ts=100.1)
        sig_b = detector.update_price("polymarket", "ETH-DOWN", 35.0, ts=100.15)

        assert sig_a is not None
        assert sig_b is not None
        assert sig_a.contract_id == "BTC-UP"
        assert sig_b.contract_id == "ETH-DOWN"
        assert detector.signal_count == 2

    def test_divergence_list_accumulates(self) -> None:
        """get_divergences returns all historical signals."""
        cfg = LatencyArbConfig(min_divergence_bps=10.0, cooldown_seconds=0.0)
        detector = LatencyArbDetector(cfg)

        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.05)
        detector.update_price("kalshi", "ETH-DOWN", 30.0, ts=100.1)
        detector.update_price("polymarket", "ETH-DOWN", 35.0, ts=100.15)

        divergences = detector.get_divergences()
        assert len(divergences) == 2
        contract_ids = {s.contract_id for s in divergences}
        assert contract_ids == {"BTC-UP", "ETH-DOWN"}

    def test_one_contract_divergent_other_not(self) -> None:
        """Only the divergent contract generates a signal."""
        cfg = LatencyArbConfig(min_divergence_bps=10.0, cooldown_seconds=0.0)
        detector = LatencyArbDetector(cfg)

        # Contract A — divergent
        detector.update_price("kalshi", "BTC-UP", 50.0, ts=100.0)
        sig_a = detector.update_price("polymarket", "BTC-UP", 55.0, ts=100.05)
        assert sig_a is not None

        # Contract B — prices agree (no divergence)
        detector.update_price("kalshi", "ETH-DOWN", 40.0, ts=100.1)
        sig_b = detector.update_price("polymarket", "ETH-DOWN", 40.0, ts=100.15)
        assert sig_b is None

        assert detector.signal_count == 1
