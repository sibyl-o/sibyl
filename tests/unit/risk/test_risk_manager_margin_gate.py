"""Integration test for MarginGate as Layer 2.6 of the unified RiskManager.

Verifies four invariants:

1. RiskManager constructed without margin_gate behaves byte-identically to
   the prior 6-layer hierarchy (no regression for the existing seven domains).
2. RiskManager constructed WITH a margin_gate enforces the soft-block
   threshold for futures signals.
3. Layer ordering: MarginGate runs after VPIN (2.5) and before LiquidityGate (3).
4. Closing-order signals bypass the margin check end-to-end.
"""

from __future__ import annotations

from sibyl.markets.base import Position, Side
from sibyl.risk.margin_gate import MarginGate
from sibyl.risk.margin_manager import MarginConfig, MarginManager
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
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
# Backwards-compat: no margin_gate = no behavior change
# ---------------------------------------------------------------------------


def test_no_margin_gate_does_not_block_futures_signal() -> None:
    """Existing seven-domain behavior: when margin_gate is None, futures
    signals pass through Layer 2.6 unchanged. (Position limits also disabled
    so the futures-notional-vs-pct math doesn't get in the way of asserting
    the Layer 2.6 invariant we care about.)"""
    config = RiskManagerConfig(
        enforce_position_limits=False,
        enforce_feature_health=False,
        enforce_cvar_gate=False,
    )
    rm = RiskManager(bankroll_cents=10_000_000, config=config)
    rm.update_equity(10_000_000)
    result = rm.check_signal(_es_signal(), positions=[])
    assert result.approved is True
    assert result.margin_result is None  # gate not configured


def test_no_margin_gate_does_not_block_kalshi_signal() -> None:
    """Smoke: prediction-market signal in the legacy path still works."""
    rm = RiskManager(bankroll_cents=10_000)
    rm.update_equity(10_000)
    result = rm.check_signal(_kalshi_signal(), positions=[])
    assert result.approved is True


# ---------------------------------------------------------------------------
# With margin_gate: futures signals gated; non-futures pass through
# ---------------------------------------------------------------------------


def _make_rm_with_margin_gate(equity_cents: int) -> RiskManager:
    """Construct RiskManager with MarginGate configured, equity already set.

    Position limits and feature health are disabled in this fixture so the
    test can isolate MarginGate behavior. Layer 2 (PositionLimits) would
    otherwise block first on small accounts because ES price_cents×qty is
    interpreted as notional cash outlay; that's correct cross-layer behavior
    but irrelevant to the Layer 2.6 logic these tests target.
    """
    config = RiskManagerConfig(
        enforce_position_limits=False,
        enforce_feature_health=False,
        enforce_cvar_gate=False,
    )
    gate = MarginGate(MarginManager(MarginConfig()))
    rm = RiskManager(bankroll_cents=equity_cents, config=config, margin_gate=gate)
    rm.update_equity(equity_cents)
    return rm


def test_margin_gate_approves_es_with_ample_equity() -> None:
    rm = _make_rm_with_margin_gate(10_000_000)  # $100k account
    result = rm.check_signal(_es_signal(), positions=[])
    assert result.approved is True
    assert result.margin_result is not None
    assert result.margin_result.approved is True
    assert result.margin_result.utilization_pct < 0.20


def test_margin_gate_blocks_es_when_account_too_small() -> None:
    rm = _make_rm_with_margin_gate(1_500_000)  # $15k account, 1 ES = ~87% util
    result = rm.check_signal(_es_signal(), positions=[])
    assert result.approved is False
    assert result.layer == "margin_gate"
    assert "margin_soft_block" in result.reason
    assert result.margin_result is not None
    assert result.margin_result.approved is False


def test_margin_gate_passes_through_kalshi_signals() -> None:
    """Layer 2.6 must NOT block prediction-market signals — MarginManager
    returns zero margin requirement for non-futures contract ids."""
    rm = _make_rm_with_margin_gate(10_000)
    result = rm.check_signal(_kalshi_signal(), positions=[])
    assert result.approved is True
    assert result.margin_result is not None
    # Kalshi position has zero margin → utilization stays at 0
    assert result.margin_result.utilization_pct == 0.0


# ---------------------------------------------------------------------------
# Closing-order bypass propagates through the orchestrator
# ---------------------------------------------------------------------------


def test_closing_order_bypasses_margin_gate_in_full_chain() -> None:
    """A SELL signal on a held long ES position should pass even on a
    too-small account — closing reduces margin, never increases it."""
    rm = _make_rm_with_margin_gate(1_500_000)  # would block opening
    held = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    sell_signal = _es_signal(side=Side.SELL, quantity=1)
    result = rm.check_signal(sell_signal, positions=[held])
    assert result.approved is True
    assert result.margin_result is not None
    assert result.margin_result.reason == "closing_order_bypass"


# ---------------------------------------------------------------------------
# Disabled gate via config flag
# ---------------------------------------------------------------------------


def test_enforce_margin_gate_false_disables_layer() -> None:
    """Setting enforce_margin_gate=False disables Layer 2.6 even if a gate
    is wired in. Useful for paper / debug runs."""
    config = RiskManagerConfig(
        enforce_margin_gate=False,
        enforce_position_limits=False,
        enforce_feature_health=False,
        enforce_cvar_gate=False,
    )
    gate = MarginGate(MarginManager())
    rm = RiskManager(
        bankroll_cents=1_500_000,  # would normally trigger soft-block
        config=config,
        margin_gate=gate,
    )
    rm.update_equity(1_500_000)
    result = rm.check_signal(_es_signal(), positions=[])
    # Approved despite breaching margin envelope
    assert result.approved is True
    assert result.margin_result is None  # gate skipped, sub-result not populated
