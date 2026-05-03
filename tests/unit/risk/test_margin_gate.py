"""Tests for MarginGate — Layer 2.6 of the risk hierarchy.

Verifies:

1. Gate approves new futures positions that fit the margin envelope.
2. Gate blocks new futures positions that would exceed soft-block threshold.
3. Closing orders bypass the check (reducing position never adds margin).
4. Non-futures signals (prediction markets, equities) pass through (zero margin).
"""

from __future__ import annotations

from sibyl.markets.base import Position, Side
from sibyl.risk.margin_gate import MarginGate
from sibyl.risk.margin_manager import MarginManager
from sibyl.trading.signal import Signal


def _es_signal(side: Side = Side.BUY, quantity: int = 1) -> Signal:
    return Signal(
        contract_id="ESM26",
        side=side,
        quantity=quantity,
        price_cents=527_500,
        edge_cents=10,
        model_prob=0.55,
        confidence=0.7,
        strategy="test_es_overlay",
        domain="futures",
        metadata={"multiplier": 50},
    )


def _kalshi_signal() -> Signal:
    return Signal(
        contract_id="KXBTC-26MAY02-T55000",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.7,
        strategy="test_kalshi",
        domain="crypto",
    )


# ---------------------------------------------------------------------------
# Approval path
# ---------------------------------------------------------------------------


def test_approves_es_signal_with_ample_equity() -> None:
    gate = MarginGate(MarginManager())
    result = gate.check(_es_signal(), positions=[], equity_cents=10_000_000)
    assert result.approved is True
    assert result.utilization_pct < 0.20  # 1 ES on $100k = 13%


def test_approves_kalshi_signal_zero_margin() -> None:
    """Prediction-market signal — zero margin requirement, always approved."""
    gate = MarginGate(MarginManager())
    result = gate.check(_kalshi_signal(), positions=[], equity_cents=10_000)
    assert result.approved is True
    assert result.utilization_pct == 0.0


# ---------------------------------------------------------------------------
# Block path
# ---------------------------------------------------------------------------


def test_blocks_when_new_position_would_breach_soft_block() -> None:
    """1 ES contract on $1500 = 87% utilization, default soft-block 70%."""
    gate = MarginGate(MarginManager())
    result = gate.check(_es_signal(), positions=[], equity_cents=1_500_000)
    assert result.approved is False
    assert "margin_soft_block" in result.reason
    assert result.utilization_pct > 0.70


def test_blocks_when_existing_positions_already_high() -> None:
    """3 existing ES contracts + new ES contract on $5M = 78% post-trade."""
    existing = [
        Position(
            contract_id=f"ES{c}26",
            side=Side.BUY,
            quantity=1,
            avg_entry_cents=527_500,
            multiplier=50,
        )
        for c in ("M",)  # one position; 3 ES would fight contract_id semantics
    ] * 3
    # Prior margin: 1 contract × $13k = $13k. Three contracts hypothetically
    # would be $39k. Add a 4th = $52k on $50k equity → blocked.
    # The list comprehension above produces 3 identical contract_ids, but
    # that's fine for the math — MarginManager just sums margin per position.
    gate = MarginGate(MarginManager())
    result = gate.check(
        _es_signal(),
        positions=existing,
        equity_cents=5_000_000,  # $50k
    )
    assert result.approved is False


# ---------------------------------------------------------------------------
# Closing-order bypass
# ---------------------------------------------------------------------------


def test_closing_order_bypasses_margin_check() -> None:
    """Selling out of a long ES position never adds margin — should always pass
    even if portfolio is at the kill threshold."""
    existing = [
        Position(
            contract_id="ESM26",
            side=Side.BUY,
            quantity=1,
            avg_entry_cents=527_500,
            multiplier=50,
        )
    ]
    sell_signal = _es_signal(side=Side.SELL, quantity=1)
    gate = MarginGate(MarginManager())
    result = gate.check(sell_signal, positions=existing, equity_cents=1_500_000)
    assert result.approved is True
    assert result.reason == "closing_order_bypass"


# ---------------------------------------------------------------------------
# Snapshot is attached to result for downstream consumers
# ---------------------------------------------------------------------------


def test_result_carries_full_snapshot() -> None:
    gate = MarginGate(MarginManager())
    result = gate.check(_es_signal(), positions=[], equity_cents=10_000_000)
    assert result.snapshot is not None
    assert result.snapshot.total_equity_cents == 10_000_000
    assert result.snapshot.initial_margin_used_cents == 1_300_000
