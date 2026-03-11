"""Tests for gap slippage in paper_vrp."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# paper_vrp is a script, not an installed module
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from paper_vrp import _apply_gap_slippage


class TestGapSlippage:
    def test_low_vix_minimal_slippage(self) -> None:
        result = _apply_gap_slippage(50, vix=12.0)
        assert result < 50  # Some slippage
        assert result > 40  # Not too much

    def test_high_vix_max_slippage(self) -> None:
        result = _apply_gap_slippage(50, vix=45.0)
        assert result < _apply_gap_slippage(50, vix=12.0)

    def test_slippage_increases_with_vix(self) -> None:
        r1 = _apply_gap_slippage(50, vix=15.0)
        r2 = _apply_gap_slippage(50, vix=30.0)
        r3 = _apply_gap_slippage(50, vix=45.0)
        assert r1 > r2 > r3

    def test_result_at_least_1(self) -> None:
        result = _apply_gap_slippage(1, vix=50.0)
        assert result >= 1
