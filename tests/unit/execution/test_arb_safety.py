"""Tests for arb legging safety — abort_pair unwind, atomic risk checks, pending orphans."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.crypto.contract_matcher import CanonicalContract, MatchedContract
from sibyl.domains.crypto.contract_registry import (
    UnifiedContractRegistry,
)
from sibyl.execution.arb_orchestrator import ArbOrchestrator, ArbOrchestratorConfig
from sibyl.execution.dual_executor import DualExchangeExecutor
from sibyl.markets.base import Order, Side
from sibyl.trading.cross_exchange_arb import (
    ArbLeg,
    ArbPair,
    CrossExchangeArbConfig,
    CrossExchangeArbStrategy,
)
from sibyl.trading.signal import Signal

# ============================================================
# Helpers
# ============================================================


def _make_signal(
    target_exchange: str = "kalshi",
    contract_id: str = "TEST-K",
    side: Side = Side.YES,
    price_cents: int = 40,
    pair_id: str = "pair-abc",
    leg_id: str = "leg-1",
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=10,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.0,
        confidence=1.0,
        strategy="cross_exchange_arb",
        domain="crypto",
        metadata={
            "target_exchange": target_exchange,
            "arb_pair_id": pair_id,
            "leg_id": leg_id,
        },
    )


def _make_canonical() -> CanonicalContract:
    return CanonicalContract(
        asset="BTC",
        strike=100000,
        expiry_date="2026-03-01",
        direction="above",
    )


def _make_matched(kalshi_yes: int = 40, poly_yes: int = 55) -> MatchedContract:
    return MatchedContract(
        canonical=_make_canonical(),
        kalshi_ticker="KXBTC-100K",
        kalshi_yes_cents=kalshi_yes,
        polymarket_token_id="0xabc123",
        polymarket_yes_cents=poly_yes,
        price_diff_cents=kalshi_yes - poly_yes,
    )


def _make_pair(
    pair_id: str = "pair-abc",
    kalshi_status: str = "filled",
    poly_status: str = "pending",
    kalshi_fill_price: int = 40,
    pair_status: str = "partial",
    age_seconds: float = 0.0,
) -> ArbPair:
    """Build an ArbPair with configurable leg states."""
    base_time = datetime.now(UTC) - timedelta(seconds=age_seconds)
    return ArbPair(
        pair_id=pair_id,
        matched=_make_matched(),
        kalshi_leg=ArbLeg(
            leg_id="leg-k",
            pair_id=pair_id,
            exchange="kalshi",
            contract_id="KXBTC-100K",
            side=Side.YES,
            price_cents=40,
            quantity=10,
            status=kalshi_status,
            order_id="ord-k1" if kalshi_status in ("submitted", "filled") else "",
            fill_price_cents=kalshi_fill_price if kalshi_status == "filled" else 0,
            created_at=base_time,
        ),
        polymarket_leg=ArbLeg(
            leg_id="leg-p",
            pair_id=pair_id,
            exchange="polymarket",
            contract_id="0xabc123",
            side=Side.NO,
            price_cents=45,
            quantity=10,
            status=poly_status,
            order_id="ord-p1" if poly_status in ("submitted", "pending") else "",
            fill_price_cents=0,
            created_at=base_time,
        ),
        expected_profit_cents=5,
        status=pair_status,
    )


def _mock_executor() -> DualExchangeExecutor:
    """Create a fully mocked DualExchangeExecutor."""
    dual = MagicMock(spec=DualExchangeExecutor)
    dual.submit_signal = AsyncMock(return_value=MagicMock(spec=Order))
    dual.submit_signals = AsyncMock(return_value=[])
    dual.cancel_all = AsyncMock(return_value=1)
    dual.set_on_fill = MagicMock()
    dual.stats = {"submitted": 0, "filled": 0, "rejected": 0, "active_orders": 0}
    return dual


def _make_orchestrator(
    enable_unwind: bool = True,
    risk_manager=None,
    alert_manager=None,
) -> tuple[ArbOrchestrator, CrossExchangeArbStrategy, DualExchangeExecutor]:
    """Build an orchestrator with a real strategy and mocked executor."""
    config = ArbOrchestratorConfig(scan_interval_seconds=1.0, enable_unwind=enable_unwind)
    strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))
    dual = _mock_executor()
    registry = UnifiedContractRegistry()
    kalshi_scanner = MagicMock()
    kalshi_scanner.scan = AsyncMock(return_value=None)
    poly_scanner = MagicMock()
    poly_scanner.scan = AsyncMock(return_value=None)

    orch = ArbOrchestrator(
        config=config,
        strategy=strategy,
        executor=dual,
        registry=registry,
        kalshi_scanner=kalshi_scanner,
        poly_scanner=poly_scanner,
        risk_manager=risk_manager,
        alert_manager=alert_manager,
    )
    return orch, strategy, dual


# ============================================================
# P2a: abort_pair() fixes
# ============================================================


class TestAbortPairFixes:
    """abort_pair() should preserve filled leg status and return the pair."""

    def test_abort_returns_pair(self):
        """abort_pair should return the ArbPair for orchestrator to act on."""
        strategy = CrossExchangeArbStrategy()
        pair = _make_pair()
        strategy._active_pairs[pair.pair_id] = pair
        result = strategy.abort_pair(pair.pair_id)
        assert result is pair
        assert result.status == "aborted"

    def test_abort_returns_none_for_missing(self):
        """abort_pair on unknown pair_id returns None."""
        strategy = CrossExchangeArbStrategy()
        assert strategy.abort_pair("nonexistent") is None

    def test_abort_returns_none_for_already_aborted(self):
        """abort_pair on already-aborted pair returns None."""
        strategy = CrossExchangeArbStrategy()
        pair = _make_pair(pair_status="aborted")
        strategy._active_pairs[pair.pair_id] = pair
        assert strategy.abort_pair(pair.pair_id) is None

    def test_abort_returns_none_for_filled(self):
        """abort_pair on fully-filled pair returns None."""
        strategy = CrossExchangeArbStrategy()
        pair = _make_pair(pair_status="filled")
        strategy._active_pairs[pair.pair_id] = pair
        assert strategy.abort_pair(pair.pair_id) is None

    def test_abort_preserves_filled_leg(self):
        """Filled leg status should NOT be overwritten to 'cancelled'."""
        strategy = CrossExchangeArbStrategy()
        pair = _make_pair(kalshi_status="filled", poly_status="submitted")
        strategy._active_pairs[pair.pair_id] = pair

        result = strategy.abort_pair(pair.pair_id)
        assert result.kalshi_leg.status == "filled"  # Preserved!
        assert result.polymarket_leg.status == "cancelled"  # Cancelled

    def test_abort_cancels_both_unfilled(self):
        """Both unfilled legs should be cancelled."""
        strategy = CrossExchangeArbStrategy()
        pair = _make_pair(
            kalshi_status="submitted",
            poly_status="pending",
            pair_status="pending",
        )
        strategy._active_pairs[pair.pair_id] = pair

        result = strategy.abort_pair(pair.pair_id)
        assert result.kalshi_leg.status == "cancelled"
        assert result.polymarket_leg.status == "cancelled"

    def test_abort_preserves_fill_price(self):
        """Fill price should be preserved on the filled leg."""
        strategy = CrossExchangeArbStrategy()
        pair = _make_pair(kalshi_status="filled", kalshi_fill_price=42)
        strategy._active_pairs[pair.pair_id] = pair

        result = strategy.abort_pair(pair.pair_id)
        assert result.kalshi_leg.fill_price_cents == 42


# ============================================================
# P2a: Orchestrator cancels exchange orders and unwinds
# ============================================================


class TestOrchestratorUnwind:
    """Orchestrator should cancel unfilled orders and unwind filled legs."""

    @pytest.mark.asyncio
    async def test_cancels_unfilled_leg_order(self):
        """Unfilled leg's order should be cancelled on the exchange."""
        orch, strategy, dual = _make_orchestrator()

        # Inject a stale partial pair (kalshi filled, poly pending with order)
        pair = _make_pair(
            kalshi_status="filled",
            poly_status="submitted",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-POLY-123"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        # Should have called cancel_all for the polymarket leg
        dual.cancel_all.assert_awaited()
        cancel_args = dual.cancel_all.call_args
        assert cancel_args[1]["contract_id"] == "0xabc123"

    @pytest.mark.asyncio
    async def test_submits_unwind_signal_for_filled_leg(self):
        """Filled leg should get an unwind signal (opposite side)."""
        orch, strategy, dual = _make_orchestrator(enable_unwind=True)

        pair = _make_pair(
            kalshi_status="filled",
            poly_status="submitted",
            kalshi_fill_price=40,
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-P"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        # Should have submitted an unwind signal
        dual.submit_signal.assert_awaited_once()
        unwind_signal = dual.submit_signal.call_args[0][0]
        assert unwind_signal.side == Side.NO  # Opposite of YES
        assert unwind_signal.contract_id == "KXBTC-100K"
        assert unwind_signal.price_cents == 60  # 100 - 40
        assert unwind_signal.strategy == "cross_exchange_arb_unwind"
        assert unwind_signal.metadata["target_exchange"] == "kalshi"
        assert unwind_signal.metadata["unwind_pair_id"] == pair.pair_id

    @pytest.mark.asyncio
    async def test_no_unwind_when_disabled(self):
        """No unwind signals when enable_unwind=False."""
        orch, strategy, dual = _make_orchestrator(enable_unwind=False)

        pair = _make_pair(
            kalshi_status="filled",
            poly_status="submitted",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-P"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        # cancel_all should still be called (always cancel unfilled orders)
        dual.cancel_all.assert_awaited()
        # But no unwind signal
        dual.submit_signal.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_cancel_when_no_order_id(self):
        """Leg without order_id should not trigger cancel (never submitted)."""
        orch, strategy, dual = _make_orchestrator()

        pair = _make_pair(
            kalshi_status="filled",
            poly_status="pending",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = ""  # Never submitted
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        # cancel_all should NOT be called (no order to cancel)
        dual.cancel_all.assert_not_awaited()
        # But unwind should still fire for the filled leg
        dual.submit_signal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_alert_includes_leg_status(self):
        """Alert should mention individual leg statuses."""
        alert_mgr = MagicMock()
        orch, strategy, dual = _make_orchestrator(alert_manager=alert_mgr)

        pair = _make_pair(
            kalshi_status="filled",
            poly_status="submitted",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-P"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        alert_mgr.alert.assert_called_once()
        call_args = alert_mgr.alert.call_args
        message = call_args[0][2]
        assert "kalshi=filled" in message
        assert "poly=cancelled" in message

    @pytest.mark.asyncio
    async def test_cancel_error_doesnt_crash(self):
        """Exception in cancel_all should not prevent unwind or alerting."""
        alert_mgr = MagicMock()
        orch, strategy, dual = _make_orchestrator(
            enable_unwind=True,
            alert_manager=alert_mgr,
        )
        dual.cancel_all = AsyncMock(side_effect=Exception("network error"))

        pair = _make_pair(
            kalshi_status="filled",
            poly_status="submitted",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-P"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()  # Should not raise

        # Unwind should still be attempted
        dual.submit_signal.assert_awaited_once()
        # Alert should still fire
        alert_mgr.alert.assert_called_once()

    @pytest.mark.asyncio
    async def test_unwind_error_doesnt_crash(self):
        """Exception in unwind submit should not crash orchestrator."""
        orch, strategy, dual = _make_orchestrator(enable_unwind=True)
        dual.submit_signal = AsyncMock(side_effect=Exception("submit failed"))

        pair = _make_pair(
            kalshi_status="filled",
            poly_status="submitted",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-P"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()  # Should not raise


# ============================================================
# P2b: Atomic risk-check arb pairs
# ============================================================


class TestAtomicRiskCheck:
    """Arb signal pairs should be risk-checked atomically: both legs or neither."""

    def _make_risk_manager(self, approve_all: bool = True):
        """Create a risk manager mock."""
        rm = MagicMock()
        result = MagicMock()
        result.approved = approve_all
        result.layer = "all_passed" if approve_all else "position_limits"
        result.reason = "" if approve_all else "blocked"
        rm.check_signal = MagicMock(
            side_effect=lambda sig: MagicMock(
                approved=approve_all,
                signal=sig,
                layer=result.layer,
                reason=result.reason,
            )
        )
        return rm

    def _make_risk_manager_selective(self, block_exchange: str):
        """Block signals for a specific exchange, approve others."""
        rm = MagicMock()

        def check(sig):
            exchange = sig.metadata.get("target_exchange", "")
            approved = exchange != block_exchange
            return MagicMock(
                approved=approved,
                signal=sig,
                layer="all_passed" if approved else "position_limits",
                reason="" if approved else f"blocked {exchange}",
            )

        rm.check_signal = MagicMock(side_effect=check)
        return rm

    @pytest.mark.asyncio
    async def test_both_legs_approved(self):
        """Both legs pass risk → both are submitted."""
        rm = self._make_risk_manager(approve_all=True)
        orch, strategy, dual = _make_orchestrator(risk_manager=rm)

        signals = [
            _make_signal(target_exchange="kalshi", pair_id="p1", leg_id="l1"),
            _make_signal(
                target_exchange="polymarket",
                pair_id="p1",
                leg_id="l2",
                contract_id="0xabc",
                side=Side.NO,
                price_cents=45,
            ),
        ]

        approved = orch._risk_check_pairs(signals)
        assert len(approved) == 2

    @pytest.mark.asyncio
    async def test_one_leg_blocked_rejects_both(self):
        """If one leg is blocked, BOTH legs are rejected (atomic)."""
        rm = self._make_risk_manager_selective(block_exchange="polymarket")
        orch, strategy, dual = _make_orchestrator(risk_manager=rm)

        # Register the pair in strategy so abort_pair can find it
        pair = _make_pair(
            pair_id="p1", pair_status="pending", kalshi_status="pending", poly_status="pending"
        )
        strategy._active_pairs["p1"] = pair

        signals = [
            _make_signal(target_exchange="kalshi", pair_id="p1", leg_id="l1"),
            _make_signal(
                target_exchange="polymarket",
                pair_id="p1",
                leg_id="l2",
                contract_id="0xabc",
                side=Side.NO,
                price_cents=45,
            ),
        ]

        approved = orch._risk_check_pairs(signals)
        assert len(approved) == 0
        # The pair should be aborted in the strategy
        assert pair.status == "aborted"

    @pytest.mark.asyncio
    async def test_no_risk_manager_passes_all(self):
        """Without a risk manager, all signals pass."""
        orch, strategy, dual = _make_orchestrator(risk_manager=None)

        signals = [
            _make_signal(target_exchange="kalshi"),
            _make_signal(target_exchange="polymarket", contract_id="0xabc"),
        ]

        approved = orch._risk_check_pairs(signals)
        assert len(approved) == 2

    @pytest.mark.asyncio
    async def test_multiple_pairs_independent(self):
        """Multiple pairs are checked independently."""
        rm = self._make_risk_manager_selective(block_exchange="polymarket")
        orch, strategy, dual = _make_orchestrator(risk_manager=rm)

        # Pair 1: has polymarket leg → will be blocked
        pair1 = _make_pair(
            pair_id="p1", pair_status="pending", kalshi_status="pending", poly_status="pending"
        )
        strategy._active_pairs["p1"] = pair1

        # Pair 2: both kalshi legs → will pass (no polymarket)
        signals = [
            _make_signal(target_exchange="kalshi", pair_id="p1", leg_id="l1"),
            _make_signal(
                target_exchange="polymarket", pair_id="p1", leg_id="l2", contract_id="0xabc"
            ),
            _make_signal(target_exchange="kalshi", pair_id="p2", leg_id="l3", contract_id="K2"),
            _make_signal(target_exchange="kalshi", pair_id="p2", leg_id="l4", contract_id="K3"),
        ]

        approved = orch._risk_check_pairs(signals)
        # Pair 1 rejected (polymarket blocked), pair 2 approved (both kalshi)
        assert len(approved) == 2
        assert all(s.metadata["arb_pair_id"] == "p2" for s in approved)

    @pytest.mark.asyncio
    async def test_solo_signals_checked_individually(self):
        """Signals without arb_pair_id are checked individually."""
        rm = self._make_risk_manager(approve_all=True)
        orch, strategy, dual = _make_orchestrator(risk_manager=rm)

        solo_signal = Signal(
            contract_id="SOLO",
            side=Side.YES,
            quantity=5,
            price_cents=50,
            edge_cents=3,
            model_prob=0.55,
            confidence=0.8,
            strategy="directional",
            metadata={},  # No arb_pair_id
        )

        approved = orch._risk_check_pairs([solo_signal])
        assert len(approved) == 1


# ============================================================
# P2c: Pending orphan detection
# ============================================================


class TestPendingOrphans:
    """get_stale_pairs() should also catch stale 'pending' pairs."""

    def test_pending_pair_detected_after_timeout(self):
        """Pending pair older than timeout should be found."""
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))
        pair = _make_pair(
            pair_status="pending",
            kalshi_status="pending",
            poly_status="pending",
            age_seconds=60,
        )
        strategy._active_pairs[pair.pair_id] = pair

        stale = strategy.get_stale_pairs()
        assert len(stale) == 1
        assert stale[0].pair_id == pair.pair_id

    def test_pending_pair_within_timeout_not_detected(self):
        """Recent pending pair should not be stale."""
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))
        pair = _make_pair(
            pair_status="pending",
            kalshi_status="pending",
            poly_status="pending",
            age_seconds=5,
        )
        strategy._active_pairs[pair.pair_id] = pair

        stale = strategy.get_stale_pairs()
        assert len(stale) == 0

    def test_partial_still_detected(self):
        """Partial pairs are still detected (backward compat)."""
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))
        pair = _make_pair(
            pair_status="partial",
            kalshi_status="filled",
            poly_status="submitted",
            age_seconds=60,
        )
        strategy._active_pairs[pair.pair_id] = pair

        stale = strategy.get_stale_pairs()
        assert len(stale) == 1

    def test_filled_not_detected(self):
        """Fully filled pairs are never stale."""
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))
        pair = _make_pair(pair_status="filled", age_seconds=9999)
        strategy._active_pairs[pair.pair_id] = pair

        stale = strategy.get_stale_pairs()
        assert len(stale) == 0

    def test_aborted_not_detected(self):
        """Already-aborted pairs are never stale."""
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))
        pair = _make_pair(pair_status="aborted", age_seconds=9999)
        strategy._active_pairs[pair.pair_id] = pair

        stale = strategy.get_stale_pairs()
        assert len(stale) == 0

    def test_mixed_statuses(self):
        """Only pending and partial pairs are detected, not filled/aborted."""
        strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig(unhedged_timeout_seconds=30.0))

        strategy._active_pairs["p1"] = _make_pair(
            pair_id="p1",
            pair_status="pending",
            age_seconds=60,
            kalshi_status="pending",
            poly_status="pending",
        )
        strategy._active_pairs["p2"] = _make_pair(
            pair_id="p2",
            pair_status="partial",
            age_seconds=60,
            kalshi_status="filled",
            poly_status="submitted",
        )
        strategy._active_pairs["p3"] = _make_pair(
            pair_id="p3",
            pair_status="filled",
            age_seconds=60,
        )
        strategy._active_pairs["p4"] = _make_pair(
            pair_id="p4",
            pair_status="aborted",
            age_seconds=60,
        )

        stale = strategy.get_stale_pairs()
        stale_ids = {p.pair_id for p in stale}
        assert stale_ids == {"p1", "p2"}


# ============================================================
# Integration: full stale pair → cancel → unwind flow
# ============================================================


class TestStaleToUnwindFlow:
    """End-to-end: stale pair detection → abort → cancel → unwind."""

    @pytest.mark.asyncio
    async def test_full_flow_partial_pair(self):
        """Partial pair: kalshi filled, poly stale → cancel poly, unwind kalshi."""
        orch, strategy, dual = _make_orchestrator(enable_unwind=True)

        pair = _make_pair(
            kalshi_status="filled",
            kalshi_fill_price=40,
            poly_status="submitted",
            pair_status="partial",
            age_seconds=60,
        )
        pair.polymarket_leg.order_id = "ORD-POLY"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        # 1. Pair is aborted
        assert pair.status == "aborted"
        # 2. Filled leg status preserved
        assert pair.kalshi_leg.status == "filled"
        # 3. Unfilled leg cancelled
        assert pair.polymarket_leg.status == "cancelled"
        # 4. Exchange order cancelled
        dual.cancel_all.assert_awaited()
        # 5. Unwind signal submitted for filled leg
        dual.submit_signal.assert_awaited_once()
        unwind = dual.submit_signal.call_args[0][0]
        assert unwind.side == Side.NO  # Opposite of YES
        assert unwind.price_cents == 60  # 100 - 40

    @pytest.mark.asyncio
    async def test_full_flow_pending_pair(self):
        """Pending pair (neither leg filled): cancel both, no unwind needed."""
        orch, strategy, dual = _make_orchestrator(enable_unwind=True)

        pair = _make_pair(
            kalshi_status="submitted",
            poly_status="submitted",
            pair_status="pending",
            age_seconds=60,
        )
        pair.kalshi_leg.order_id = "ORD-K"
        pair.polymarket_leg.order_id = "ORD-P"
        strategy._active_pairs[pair.pair_id] = pair

        await orch._check_stale_pairs()

        # Pair aborted
        assert pair.status == "aborted"
        # Both legs cancelled
        assert pair.kalshi_leg.status == "cancelled"
        assert pair.polymarket_leg.status == "cancelled"
        # Both exchange orders cancelled (cancel_all called for each)
        assert dual.cancel_all.await_count == 2
        # No unwind needed (nothing was filled)
        dual.submit_signal.assert_not_awaited()
