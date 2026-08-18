"""Tests for DailyReconciler._read_checkpoint schema tolerance.

Regression coverage for the 2026-05-28 equities_alpaca false-halt: the
equities paper trader wrote positions as ``{"qty": "15"}`` (string,
`qty` key) while the reconciler read ``quantity`` → empty internal book
→ 9 false "missing position" mismatches → reconciliation_escalation →
halt. The reader is now tolerant of both `quantity` and `qty`, and
coerces string/float values to int.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from sibyl.markets.base import Side
from sibyl.monitoring.reconciliation_report import DailyReconciler


def _reconciler(checkpoint: Path) -> DailyReconciler:
    # client is unused by _read_checkpoint; pass a dummy object.
    return DailyReconciler(client=object(), checkpoint_path=str(checkpoint))


def _write(checkpoint: Path, positions: dict) -> None:
    checkpoint.write_text(
        json.dumps({"positions": positions, "cash_cents": 1000, "realized_pnl_cents": 0})
    )


def test_reads_canonical_quantity_int(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    _write(cp, {"AXON": {"quantity": 1}, "CPRT": {"quantity": 15}})
    out = _reconciler(cp)._read_checkpoint()
    assert out["positions"] == {"AXON": 1, "CPRT": 15}


def test_reads_legacy_qty_string(tmp_path: Path) -> None:
    # The exact shape paper_equities.py wrote pre-fix.
    cp = tmp_path / "state.json"
    _write(cp, {"AXON": {"qty": "1"}, "CPRT": {"qty": "15"}, "DRI": {"qty": "2"}})
    out = _reconciler(cp)._read_checkpoint()
    assert out["positions"] == {"AXON": 1, "CPRT": 15, "DRI": 2}


def test_quantity_takes_precedence_over_qty(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    _write(cp, {"AXON": {"quantity": 5, "qty": "99"}})
    out = _reconciler(cp)._read_checkpoint()
    assert out["positions"] == {"AXON": 5}


def test_fractional_qty_string_coerced_to_int(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    _write(cp, {"SPY": {"qty": "1.5"}})
    out = _reconciler(cp)._read_checkpoint()
    assert out["positions"] == {"SPY": 1}  # int(float("1.5")) == 1


def test_zero_and_negative_filtered(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    _write(cp, {"A": {"qty": "0"}, "B": {"quantity": 0}, "C": {"qty": "3"}})
    out = _reconciler(cp)._read_checkpoint()
    assert out["positions"] == {"C": 3}


def test_malformed_value_treated_as_zero(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    _write(cp, {"A": {"qty": "notanumber"}, "B": {"qty": None}, "C": {"quantity": 4}})
    out = _reconciler(cp)._read_checkpoint()
    assert out["positions"] == {"C": 4}


def test_missing_checkpoint_returns_empty(tmp_path: Path) -> None:
    out = _reconciler(tmp_path / "absent.json")._read_checkpoint()
    assert out == {}


# ─── Balance equity formula (2026-05-29 double-count fix) ───────────────────
#
# The exchange's get_balance_cents() returns TOTAL account equity (cash +
# market value of holdings). The reader must produce a comparable internal
# equity. The previous `cash + realized_pnl` double-counted realized P&L
# (cash already reflects it) → ~$85k phantom balance diff → daily false halt.


def test_equity_prefers_top_level_equity_cents(tmp_path: Path) -> None:
    """Priority 1: the authoritative snapshot the equities trader persists."""
    cp = tmp_path / "state.json"
    cp.write_text(
        json.dumps(
            {
                "positions": {"AXON": {"quantity": 1, "market_value_cents": 40000}},
                "cash_cents": 9_476_847,
                "realized_pnl_cents": 8_852_764,  # must be IGNORED (double-count)
                "equity_cents": 9_842_575,
            }
        )
    )
    out = _reconciler(cp)._read_checkpoint()
    assert out["equity_cents"] == 9_842_575
    # Regression guard: the old formula would have returned cash + realized.
    assert out["equity_cents"] != 9_476_847 + 8_852_764


def test_equity_reconstructed_from_cash_plus_market_value(tmp_path: Path) -> None:
    """Priority 2: no top-level equity_cents → cash + Σ market_value_cents."""
    cp = tmp_path / "state.json"
    cp.write_text(
        json.dumps(
            {
                "positions": {
                    "AXON": {"quantity": 1, "market_value_cents": 39220},
                    "TJX": {"quantity": 2, "market_value_cents": 22000},
                },
                "cash_cents": 100_000,
                "realized_pnl_cents": 5_000,  # must be IGNORED
            }
        )
    )
    out = _reconciler(cp)._read_checkpoint()
    assert out["equity_cents"] == 100_000 + 39220 + 22000


def test_equity_falls_back_to_cash_only(tmp_path: Path) -> None:
    """Priority 3: no equity_cents and no market values → cash alone.

    Crucially NOT cash + realized_pnl (the double-count regression)."""
    cp = tmp_path / "state.json"
    cp.write_text(
        json.dumps(
            {
                "positions": {"BTC": {"quantity": 1}},
                "cash_cents": 100_000,
                "realized_pnl_cents": 50_000,
            }
        )
    )
    out = _reconciler(cp)._read_checkpoint()
    assert out["equity_cents"] == 100_000


# ─── Relative balance tolerance (2026-05-29) ────────────────────────────────


@dataclass
class _FakePos:
    """Models what the REAL clients return: magnitude + side.

    Audit finding R1, third instance. This carried only `contract_id` and
    `quantity`, so a SHORT was unrepresentable and the reconciler's unsigned
    comparison against a signed internal checkpoint could never be caught here.
    Both real converters put the sign in `.side` and `abs()` the quantity
    (`public/schemas.py`, `alpaca/client.py`), and Public's docstring says so
    outright.
    """

    contract_id: str
    quantity: int
    side: Side = Side.BUY


class _FakeClient:
    """Minimal MarketClient for DailyReconciler.run()."""

    def __init__(self, positions: list[_FakePos], balance_cents: int) -> None:
        self._positions = positions
        self._balance_cents = balance_cents

    async def get_positions(self) -> list[_FakePos]:
        return self._positions

    async def get_balance_cents(self) -> int:
        return self._balance_cents


def _state_with_equity(tmp_path: Path, *, positions: dict, equity_cents: int) -> Path:
    cp = tmp_path / "state.json"
    cp.write_text(
        json.dumps({"positions": positions, "cash_cents": 0, "equity_cents": equity_cents})
    )
    return cp


@pytest.mark.asyncio
async def test_balance_drift_within_relative_tolerance_is_clean(tmp_path: Path) -> None:
    # Internal equity ~$98,426; exchange ~$98,532 — $107 mark-to-market drift
    # on a ~$98k book is well under the 1% tolerance ($985) → CLEAN.
    cp = _state_with_equity(
        tmp_path,
        positions={"AXON": {"quantity": 1, "market_value_cents": 40000}},
        equity_cents=9_842_575,
    )
    client = _FakeClient([_FakePos("AXON", 1)], balance_cents=9_853_245)
    reconciler = DailyReconciler(
        client=client, checkpoint_path=str(cp), output_dir=str(tmp_path / "out")
    )
    report = await reconciler.run()
    assert report.balance_diff_cents == 9_853_245 - 9_842_575  # ~$107
    assert report.clean is True


@pytest.mark.asyncio
async def test_large_balance_diff_still_flags(tmp_path: Path) -> None:
    # A genuine multi-thousand-dollar gap (> 1%) must still report non-clean.
    cp = _state_with_equity(
        tmp_path,
        positions={"AXON": {"quantity": 1, "market_value_cents": 40000}},
        equity_cents=9_842_575,
    )
    client = _FakeClient([_FakePos("AXON", 1)], balance_cents=9_842_575 + 500_000)  # +$5k
    reconciler = DailyReconciler(
        client=client, checkpoint_path=str(cp), output_dir=str(tmp_path / "out")
    )
    report = await reconciler.run()
    assert report.clean is False


@pytest.mark.asyncio
async def test_dollar_floor_applies_to_tiny_book(tmp_path: Path) -> None:
    # Near-zero balance: the $1 floor (not 1% → 0) governs. 50¢ diff is clean.
    cp = _state_with_equity(tmp_path, positions={}, equity_cents=50)
    client = _FakeClient([], balance_cents=100)  # 50¢ diff, under $1 floor
    reconciler = DailyReconciler(
        client=client, checkpoint_path=str(cp), output_dir=str(tmp_path / "out")
    )
    report = await reconciler.run()
    assert report.clean is True


@pytest.mark.asyncio
async def test_balance_clean_separates_position_only_mismatch(tmp_path: Path) -> None:
    """The equities_alpaca scenario: internal book holds 9, exchange holds 0,
    but equity reconciles within tolerance. ``clean`` is False (positions
    diverge) yet ``balance_clean`` is True — the flag the escalation guard uses
    to NOT auto-halt on a position-only/equity-clean mismatch."""
    cp = _state_with_equity(
        tmp_path,
        positions={"AXON": {"quantity": 1}, "CPRT": {"quantity": 15}},
        equity_cents=9_847_243,
    )
    # Exchange flat (0 positions) but balance agrees within $112 (< 1% of $98k).
    client = _FakeClient([], balance_cents=9_858_445)
    reconciler = DailyReconciler(
        client=client, checkpoint_path=str(cp), output_dir=str(tmp_path / "out")
    )
    report = await reconciler.run()
    assert len(report.position_mismatches) == 2
    assert report.clean is False  # positions diverge
    assert report.balance_clean is True  # but equity reconciles


@pytest.mark.asyncio
async def test_balance_clean_false_on_equity_divergence(tmp_path: Path) -> None:
    """A genuine equity gap sets balance_clean False (so the escalation guard
    does NOT exempt it — real drift still halts)."""
    cp = _state_with_equity(tmp_path, positions={}, equity_cents=9_842_575)
    client = _FakeClient([], balance_cents=9_842_575 + 500_000)  # +$5k
    reconciler = DailyReconciler(
        client=client, checkpoint_path=str(cp), output_dir=str(tmp_path / "out")
    )
    report = await reconciler.run()
    assert report.balance_clean is False
    assert report.clean is False


def test_a_SHORT_exchange_position_is_compared_SIGNED(tmp_path) -> None:
    """Audit finding R1, SECOND call site — found by grepping for the pattern
    rather than trusting the audit had named them all.

    Internal checkpoints are SIGNED by convention (``options_sleeve.py:184``
    "symbol -> signed qty"; ``option_intent_ports.py:62``). ``get_positions()``
    returns MAGNITUDE + side. Taking ``.quantity`` alone compared a signed
    internal -50 against an unsigned exchange +50 and reported a 100-unit
    mismatch that did not exist — or, on a genuinely drifted short, masked a
    real one. Either way the drift report was lying.
    """
    ckpt = tmp_path / "ckpt.json"
    ckpt.write_text(
        json.dumps({"positions": {"AAPL": {"quantity": -50}}, "equity_cents": 1_000_000})
    )
    client = _FakeClient(
        [_FakePos(contract_id="AAPL", quantity=50, side=Side.SELL)],
        balance_cents=1_000_000,
    )
    report = asyncio.run(
        DailyReconciler(
            client=client,
            checkpoint_path=str(ckpt),
            output_dir=str(tmp_path),
            alert_path=str(tmp_path / "alerts.jsonl"),
        ).run()
    )
    assert report.exchange_positions == {"AAPL": -50}, report.exchange_positions
    assert not report.position_mismatches, (
        f"a matching short must not read as drift: {report.position_mismatches}"
    )
