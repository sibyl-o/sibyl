"""Multiplier-aware P&L parity tests.

Locks down the contract-multiplier fix in ``Position.unrealized_pnl_cents``.
Two invariants:

1. Default ``multiplier=1`` produces byte-identical P&L to the pre-fix
   formula for prediction-market YES/NO and equity BUY/SELL positions.
2. Non-unit ``multiplier`` correctly scales P&L for futures contracts.
   Golden values cover ES/MES (CME equity index), ZN (CBOT 10y Treasury),
   6E (CME EUR FX), MBT (CME micro Bitcoin).

Reference: CME contract specs at https://www.cmegroup.com/markets/.
"""

from __future__ import annotations

import pytest

from sibyl.markets.base import Position, Side


# ---------------------------------------------------------------------------
# Backwards-compat: multiplier=1 default preserves prior behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("side", "entry", "current", "qty", "expected_pnl"),
    [
        (Side.YES, 50, 60, 10, 100),    # YES profit: (60-50) * 10
        (Side.YES, 50, 40, 10, -100),   # YES loss
        (Side.NO, 50, 40, 10, 100),     # NO profit: ((100-40)-50) * 10 = 10*10
        (Side.NO, 50, 60, 10, -100),    # NO loss
        (Side.BUY, 100, 110, 5, 50),    # equity BUY profit
        (Side.BUY, 100, 90, 5, -50),    # equity BUY loss
        (Side.SELL, 100, 90, 5, 50),    # short SELL profit
        (Side.SELL, 100, 110, 5, -50),  # short SELL loss
    ],
)
def test_default_multiplier_preserves_legacy_pnl(
    side: Side, entry: int, current: int, qty: int, expected_pnl: int
) -> None:
    """Default multiplier=1 must produce identical P&L to the pre-fix formula."""
    pos = Position(
        contract_id="LEGACY-TEST",
        side=side,
        quantity=qty,
        avg_entry_cents=entry,
    )
    assert pos.multiplier == 1, "default multiplier must be 1"
    assert pos.unrealized_pnl_cents(current) == expected_pnl


# ---------------------------------------------------------------------------
# Futures: multiplier > 1 correctly scales P&L
# ---------------------------------------------------------------------------


# Each row: (description, side, entry_cents, current_cents, qty, multiplier, expected_pnl_cents)
#
# All cents math: 1 index point = 100 cents in our convention because we store
# prices in cents. So an ES move from 5275.00 -> 5280.00 = entry_cents=527500,
# current_cents=528000, delta=500 cents = 5 index points. With multiplier=50
# (ES is $50/point), P&L = 500 * 1 * 50 = 25,000 cents = $250.00.
FUTURES_GOLDEN = [
    # ES e-mini: $50/point. 5-point move on 1 contract = $250 = 25,000¢.
    ("ES_long_5pt_up", Side.BUY, 527_500, 528_000, 1, 50, 25_000),
    ("ES_long_5pt_down", Side.BUY, 527_500, 527_000, 1, 50, -25_000),
    ("ES_short_5pt_up", Side.SELL, 527_500, 528_000, 1, 50, -25_000),
    # MES micro e-mini: $5/point. 5-point move on 1 contract = $25 = 2,500¢.
    ("MES_long_5pt_up", Side.BUY, 527_500, 528_000, 1, 5, 2_500),
    ("MES_long_10pt_2qty", Side.BUY, 527_500, 528_500, 2, 5, 10_000),
    # ZN 10-year Treasury note: $1000/point, but priced in 32nds. Use simplified
    # whole-point arithmetic for the test: a 1-point move = $1000 = 100,000¢.
    # Entry 110 (= 11000¢), current 111 (= 11100¢), 1 contract, multiplier=1000:
    # delta=100, qty=1, mult=1000 → 100,000¢ = $1000.
    ("ZN_long_1pt_up", Side.BUY, 11_000, 11_100, 1, 1000, 100_000),
    ("ZN_short_1pt_up", Side.SELL, 11_000, 11_100, 1, 1000, -100_000),
    # 6E EUR/USD futures: 125,000 EUR notional, $0.0001 tick = $12.50.
    # Multiplier in our integer scheme: 125_000 EUR per contract, but P&L is
    # quoted in USD per move in EUR/USD price. A $0.0001 (1 pip) move on 1
    # contract = $12.50 = 1,250¢. With prices stored in cents
    # (1.0850 -> 10850¢), a 1-cent (= $0.0001 in price) delta * 1 qty * 1250
    # multiplier = 1,250¢. multiplier=1250 captures notional-per-cent.
    ("6E_long_1pip_up", Side.BUY, 10_850, 10_851, 1, 1_250, 1_250),
    # MBT micro Bitcoin: $0.10 per 1.0 BTC index point movement, contract size
    # 0.10 BTC. So if BTC moves $1.00, P&L per 1 contract = $0.10 = 10¢.
    # Entry 6,000,000¢ ($60,000), current 6,000,100¢ ($60,001) = 100¢ delta,
    # multiplier=0.10... but multiplier is int. Use the cents-aware encoding:
    # a $1 BTC move = 100¢ price delta; P&L per MBT contract = 10¢.
    # multiplier = 10/100 = 0.10 — non-integer. Skip MBT in integer-multiplier
    # tests; MBT requires Phase 0 proper's point_value_cents field. Documented
    # here as a known limitation of the hotfix-scope multiplier-only model.
]


@pytest.mark.parametrize(
    ("description", "side", "entry", "current", "qty", "multiplier", "expected_pnl"),
    FUTURES_GOLDEN,
    ids=[row[0] for row in FUTURES_GOLDEN],
)
def test_futures_multiplier_pnl(
    description: str,
    side: Side,
    entry: int,
    current: int,
    qty: int,
    multiplier: int,
    expected_pnl: int,
) -> None:
    """Non-unit multiplier produces correct P&L for futures contracts."""
    pos = Position(
        contract_id=f"FUT-{description}",
        side=side,
        quantity=qty,
        avg_entry_cents=entry,
        multiplier=multiplier,
    )
    assert pos.unrealized_pnl_cents(current) == expected_pnl, (
        f"{description}: expected {expected_pnl}, got {pos.unrealized_pnl_cents(current)}"
    )


# ---------------------------------------------------------------------------
# Cost basis remains multiplier-agnostic (intentional: see Phase 0 proper)
# ---------------------------------------------------------------------------


def test_cost_basis_unaffected_by_multiplier() -> None:
    """cost_basis_cents is the bookkeeping value avg_entry * qty, not notional.

    Notional-via-multiplier belongs to a future ``notional_cents`` property
    introduced when FuturesContractRegistry lands (Phase 0 proper).
    """
    pos = Position(
        contract_id="ES-TEST",
        side=Side.BUY,
        quantity=2,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    assert pos.cost_basis_cents == 1_055_000  # 527500 * 2; multiplier ignored


# ---------------------------------------------------------------------------
# Catastrophic-bug regression: 50x ES underestimate from pre-fix formula
# ---------------------------------------------------------------------------


def test_es_pre_fix_formula_was_off_by_50x() -> None:
    """Documents the size of the bug this hotfix closes.

    A 5-point ES move on 1 long contract is worth $250 = 25,000¢.
    The pre-fix formula returned 500¢ (= $5.00) — a 50x underestimate.
    """
    pos = Position(
        contract_id="ES-BUG-DOC",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    correct_pnl = pos.unrealized_pnl_cents(528_000)
    pre_fix_would_have_returned = (528_000 - 527_500) * 1  # no multiplier
    assert correct_pnl == 25_000
    assert pre_fix_would_have_returned == 500
    assert correct_pnl == pre_fix_would_have_returned * 50
