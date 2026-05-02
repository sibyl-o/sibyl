"""Tests for MarginManager — margin requirement, snapshot, would-exceed.

Three invariants:

1. Non-futures positions return zero margin (legacy domains see no change).
2. Futures positions populate margin from configs/futures_margins.json
   and produce sane portfolio snapshots.
3. Cross-product offsets reduce combined margin on opposite-side
   correlated pairs (long ES + short NQ) but not on same-side pairs.
"""

from __future__ import annotations

import pytest

from sibyl.markets.base import Position, Side
from sibyl.risk.margin_manager import MarginConfig, MarginManager


@pytest.fixture(scope="module")
def manager() -> MarginManager:
    return MarginManager()


# ---------------------------------------------------------------------------
# Per-position requirement
# ---------------------------------------------------------------------------


def test_es_position_has_initial_margin(manager: MarginManager) -> None:
    pos = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    req = manager.requirement(pos)
    assert req.instrument_root == "ES"
    # ES initial margin from config: $13,000 = 1,300,000 cents per contract
    assert req.initial_margin_cents == 1_300_000
    assert req.maintenance_margin_cents == 1_180_000


def test_mes_position_has_smaller_margin(manager: MarginManager) -> None:
    pos = Position(
        contract_id="MESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=5,
    )
    req = manager.requirement(pos)
    assert req.instrument_root == "MES"
    assert req.initial_margin_cents == 130_000  # 10x cheaper than ES


def test_quantity_multiplies_margin(manager: MarginManager) -> None:
    pos = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=3,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    req = manager.requirement(pos)
    assert req.initial_margin_cents == 1_300_000 * 3


def test_short_position_uses_absolute_quantity(manager: MarginManager) -> None:
    pos = Position(
        contract_id="ESM26",
        side=Side.SELL,
        quantity=2,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    req = manager.requirement(pos)
    # Margin is symmetric for long/short
    assert req.initial_margin_cents == 1_300_000 * 2


# ---------------------------------------------------------------------------
# Non-futures positions return zero margin (legacy domains untouched)
# ---------------------------------------------------------------------------


def test_kalshi_position_has_zero_margin(manager: MarginManager) -> None:
    """Prediction-market position contract id doesn't match any futures root."""
    pos = Position(
        contract_id="KXBTC-26MAY02-T55000",
        side=Side.YES,
        quantity=10,
        avg_entry_cents=50,
    )
    req = manager.requirement(pos)
    assert req.initial_margin_cents == 0
    assert req.maintenance_margin_cents == 0
    assert req.source == "non-futures"


def test_equity_position_has_zero_margin(manager: MarginManager) -> None:
    pos = Position(
        contract_id="AAPL",
        side=Side.BUY,
        quantity=10,
        avg_entry_cents=18_000,
    )
    req = manager.requirement(pos)
    assert req.initial_margin_cents == 0


# ---------------------------------------------------------------------------
# Snapshot — portfolio aggregation
# ---------------------------------------------------------------------------


def test_snapshot_empty_portfolio(manager: MarginManager) -> None:
    snap = manager.snapshot([], equity_cents=10_000_000)
    assert snap.initial_margin_used_cents == 0
    assert snap.margin_utilization_pct == 0
    assert snap.free_margin_cents == 10_000_000


def test_snapshot_single_es_long(manager: MarginManager) -> None:
    pos = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    snap = manager.snapshot([pos], equity_cents=10_000_000)
    assert snap.initial_margin_used_cents == 1_300_000
    assert snap.margin_utilization_pct == pytest.approx(0.13)
    assert snap.free_margin_cents == 10_000_000 - 1_300_000


def test_snapshot_long_es_plus_short_nq_gets_offset(manager: MarginManager) -> None:
    """Opposite-side ES + NQ positions get a correlation-based offset."""
    es = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    nq = Position(
        contract_id="NQM26",
        side=Side.SELL,
        quantity=1,
        avg_entry_cents=1_900_000,
        multiplier=20,
    )
    snap = manager.snapshot([es, nq], equity_cents=20_000_000)
    # Without offset: 1,300,000 + 1,900,000 = 3,200,000
    # With ES-NQ correlation 0.95, offset = 0.95 * min(1.3M, 1.9M) = 1,235,000
    # Net initial = 3,200,000 - 1,235,000 = 1,965,000
    assert snap.cross_offset_cents == 1_235_000
    assert snap.initial_margin_used_cents == 3_200_000 - 1_235_000


def test_snapshot_long_es_plus_long_nq_no_offset(manager: MarginManager) -> None:
    """Same-side ES + NQ positions do NOT get an offset (correlation amplifies)."""
    es = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    nq = Position(
        contract_id="NQM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=1_900_000,
        multiplier=20,
    )
    snap = manager.snapshot([es, nq], equity_cents=20_000_000)
    assert snap.cross_offset_cents == 0
    assert snap.initial_margin_used_cents == 3_200_000


# ---------------------------------------------------------------------------
# would_exceed — soft-block prediction
# ---------------------------------------------------------------------------


def test_would_exceed_at_low_utilization_returns_false(manager: MarginManager) -> None:
    """Plenty of equity headroom — should not block."""
    new = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    blocked, reason = manager.would_exceed([], new, equity_cents=10_000_000)
    assert blocked is False
    assert reason == ""


def test_would_exceed_above_soft_block_returns_true(manager: MarginManager) -> None:
    """1 ES contract on a $1500 account = 87% utilization → soft-block at 70%."""
    new = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    blocked, reason = manager.would_exceed([], new, equity_cents=1_500_000)
    assert blocked is True
    assert "margin_soft_block" in reason


def test_would_exceed_with_zero_equity_blocks(manager: MarginManager) -> None:
    new = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    blocked, reason = manager.would_exceed([], new, equity_cents=0)
    assert blocked is True


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


def test_config_rejects_inverted_thresholds() -> None:
    with pytest.raises(ValueError, match="warning <= soft_block"):
        MarginConfig(
            warning_utilization_pct=0.90,
            soft_block_utilization_pct=0.70,
            kill_switch_utilization_pct=0.85,
        )


def test_config_rejects_out_of_range_threshold() -> None:
    with pytest.raises(ValueError, match="must be in"):
        MarginConfig(warning_utilization_pct=1.5)


# ---------------------------------------------------------------------------
# Correlation lookup
# ---------------------------------------------------------------------------


def test_correlation_es_nq_high(manager: MarginManager) -> None:
    assert manager.correlation("ES", "NQ") == 0.95
    assert manager.correlation("NQ", "ES") == 0.95  # symmetric


def test_correlation_unknown_pair_zero(manager: MarginManager) -> None:
    assert manager.correlation("ES", "GC") == 0.0


def test_correlation_same_root_unity(manager: MarginManager) -> None:
    assert manager.correlation("ES", "ES") == 1.0


# ---------------------------------------------------------------------------
# Root inference from contract id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("contract_id", "expected_root"),
    [
        ("ESM26", "ES"),
        ("ESH27", "ES"),
        ("MESM26", "MES"),
        ("MNQM26", "MNQ"),
        ("M2KM26", "M2K"),
        ("ZNH26", "ZN"),
        ("VXK26", "VX"),
        ("CLM26", "CL"),
    ],
)
def test_infer_root(manager: MarginManager, contract_id: str, expected_root: str) -> None:
    pos = Position(contract_id=contract_id, side=Side.BUY, quantity=1, avg_entry_cents=100)
    req = manager.requirement(pos)
    assert req.instrument_root == expected_root


def test_infer_root_returns_none_for_kalshi_id() -> None:
    """Kalshi contract ids don't match any futures root."""
    mgr = MarginManager()
    pos = Position(
        contract_id="KXBTC-26MAY02-T55000",
        side=Side.YES,
        quantity=1,
        avg_entry_cents=50,
    )
    req = mgr.requirement(pos)
    assert req.instrument_root == ""
    assert req.source == "non-futures"
