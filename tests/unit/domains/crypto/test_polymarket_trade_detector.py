"""Tests for PolymarketTradeDetector — WebSocket-based real-time trade detection."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.polymarket_trade_detector import (
    PolymarketTradeDetector,
    TradeDetectorConfig,
)
from sibyl.domains.crypto.polymarket_wallet_monitor import (
    LeaderProfile,
    TradeEvent,
)


def _make_profile(
    wallet: str = "0xabc",
    name: str = "Theo4",
    rank: int = 1,
    roi: float = 0.50,
) -> LeaderProfile:
    return LeaderProfile(
        wallet=wallet,
        name=name,
        rank=rank,
        pnl=roi * 1_000_000,
        volume=1_000_000,
        roi=roi,
        bucket="conviction",
    )


# ── Market watching ─────────────────────────────────────────────────


class TestWatchedMarkets:
    def test_update_watched_markets(self) -> None:
        detector = PolymarketTradeDetector()
        leaders = {"0xabc": _make_profile(wallet="0xabc")}
        positions = {"0xabc": {"tok1", "tok2"}}
        detector.update_watched_markets(leaders, positions)

        assert len(detector._market_leaders) == 2
        assert "0xabc" in detector._market_leaders["tok1"]
        assert "0xabc" in detector._market_leaders["tok2"]

    def test_multiple_leaders_same_market(self) -> None:
        detector = PolymarketTradeDetector()
        leaders = {
            "0xabc": _make_profile(wallet="0xabc"),
            "0xdef": _make_profile(wallet="0xdef"),
        }
        positions = {"0xabc": {"tok1"}, "0xdef": {"tok1"}}
        detector.update_watched_markets(leaders, positions)

        assert len(detector._market_leaders["tok1"]) == 2

    def test_empty_positions(self) -> None:
        detector = PolymarketTradeDetector()
        detector.update_watched_markets({}, {})
        assert len(detector._market_leaders) == 0


# ── Signal building ─────────────────────────────────────────────────


class TestBuildSignalFromEvent:
    def test_signal_from_event(self) -> None:
        detector = PolymarketTradeDetector()
        event = TradeEvent(
            trade_id="t1",
            wallet="0xabc",
            token_id="tok1",
            side="BUY",
            size=1000,
            price_cents=42,
            timestamp="2026-03-19T15:00:00Z",
            market_slug="test-market",
        )
        profile = _make_profile()
        signal = detector._build_signal_from_event(event, profile)

        assert signal.leader_wallet == "0xabc"
        assert signal.token_id == "tok1"
        assert signal.side == "BUY"
        assert signal.leader_price_cents == 42
        assert signal.leader_size == 1000
        assert signal.leader_name == "Theo4"

    def test_confidence_clamped(self) -> None:
        detector = PolymarketTradeDetector()
        event = TradeEvent(
            trade_id="t1",
            wallet="0xabc",
            token_id="tok1",
            side="BUY",
            size=1000,
            price_cents=42,
            timestamp="2026-03-19T15:00:00Z",
        )
        # Very high ROI
        profile = _make_profile(roi=2.0)
        signal = detector._build_signal_from_event(event, profile)
        assert signal.leader_confidence <= 1.0


# ── WS event handling ───────────────────────────────────────────────


class TestWSEventHandling:
    @pytest.mark.asyncio
    async def test_no_candidates_returns_empty(self) -> None:
        detector = PolymarketTradeDetector()
        # No watched markets → no candidates
        signals = await detector.handle_ws_trade_event("unknown_token")
        assert signals == []
        assert detector.false_positives == 1

    @pytest.mark.asyncio
    async def test_event_increments_counter(self) -> None:
        detector = PolymarketTradeDetector()
        detector._market_leaders = {"tok1": {"0xabc"}}
        detector._leaders = {"0xabc": _make_profile()}
        # Will fail the HTTP call (no server), but should increment counter
        signals = await detector.handle_ws_trade_event("tok1")
        assert detector.ws_events_received == 1


# ── Stats ───────────────────────────────────────────────────────────


class TestTradeDetectorStats:
    def test_initial_stats(self) -> None:
        detector = PolymarketTradeDetector()
        stats = detector.stats
        assert stats["ws_events_received"] == 0
        assert stats["trades_detected"] == 0
        assert stats["markets_watched"] == 0
        assert stats["leaders_tracked"] == 0

    def test_stats_after_update(self) -> None:
        detector = PolymarketTradeDetector()
        leaders = {"0xabc": _make_profile()}
        positions = {"0xabc": {"tok1", "tok2"}}
        detector.update_watched_markets(leaders, positions)

        stats = detector.stats
        assert stats["markets_watched"] == 2
        assert stats["leaders_tracked"] == 1


# ── Config ──────────────────────────────────────────────────────────


class TestTradeDetectorConfig:
    def test_default_config(self) -> None:
        cfg = TradeDetectorConfig()
        assert cfg.max_concurrent_confirms == 5
        assert cfg.request_timeout_s == 5.0
        assert cfg.reconnect_delay_s == 3.0
