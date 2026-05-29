"""Tests for DailyReconciler._read_checkpoint schema tolerance.

Root cause of the daily equities_alpaca false halt (2026-05-28): the equities
paper trader persists positions as ``{"qty": "15"}`` (string under the ``qty``
key) while the reader expected ``{"quantity": 15}`` (int). The reader silently
read a populated 9-position book as empty, escalating a healthy Festina book to
a halt every day. ``_read_checkpoint`` is now tolerant of both schemas.
"""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.monitoring.reconciliation_report import DailyReconciler


def _reconciler(checkpoint: Path) -> DailyReconciler:
    return DailyReconciler(client=object(), checkpoint_path=str(checkpoint))


def test_reads_qty_string_schema(tmp_path: Path) -> None:
    """Equities paper schema: {"qty": "15", ...} string values."""
    cp = tmp_path / "paper_equities_state.json"
    cp.write_text(
        json.dumps(
            {
                "positions": {
                    "AXON": {"qty": "15", "avg_entry_price": 700.0, "side": "long"},
                    "TJX": {"qty": "8", "side": "long"},
                },
                "cash_cents": 100_000,
                "realized_pnl_cents": 5_000,
            }
        )
    )
    result = _reconciler(cp)._read_checkpoint()
    assert result["positions"] == {"AXON": 15, "TJX": 8}
    assert result["equity_cents"] == 105_000


def test_reads_quantity_int_schema(tmp_path: Path) -> None:
    """Other-domain schema: {"quantity": 15} int values still works."""
    cp = tmp_path / "paper_crypto_state.json"
    cp.write_text(json.dumps({"positions": {"BTC": {"quantity": 3}, "ETH": {"quantity": 0}}}))
    result = _reconciler(cp)._read_checkpoint()
    # quantity 0 is filtered (qty > 0 guard)
    assert result["positions"] == {"BTC": 3}


def test_malformed_qty_coerces_to_zero(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    cp.write_text(
        json.dumps(
            {
                "positions": {
                    "GOOD": {"qty": "5"},
                    "BAD": {"qty": "not-a-number"},
                    "NONE": {"side": "long"},  # no qty/quantity at all
                }
            }
        )
    )
    result = _reconciler(cp)._read_checkpoint()
    assert result["positions"] == {"GOOD": 5}


def test_float_qty_truncates_to_int(tmp_path: Path) -> None:
    cp = tmp_path / "state.json"
    cp.write_text(json.dumps({"positions": {"FRAC": {"qty": 2.9}}}))
    result = _reconciler(cp)._read_checkpoint()
    assert result["positions"] == {"FRAC": 2}


def test_missing_checkpoint_returns_empty(tmp_path: Path) -> None:
    result = _reconciler(tmp_path / "does_not_exist.json")._read_checkpoint()
    assert result == {}
