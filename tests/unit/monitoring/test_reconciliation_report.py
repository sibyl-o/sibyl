"""Tests for DailyReconciler._read_checkpoint schema tolerance.

Regression coverage for the 2026-05-28 equities_alpaca false-halt: the
equities paper trader wrote positions as ``{"qty": "15"}`` (string,
`qty` key) while the reconciler read ``quantity`` → empty internal book
→ 9 false "missing position" mismatches → reconciliation_escalation →
halt. The reader is now tolerant of both `quantity` and `qty`, and
coerces string/float values to int.
"""

from __future__ import annotations

import json
from pathlib import Path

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
