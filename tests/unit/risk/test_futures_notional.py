"""Futures multiplier-aware notional: registry helper + position-limits cap.

Locks in the WS-1e fix: the system previously had NO multiplier-aware notional
anywhere (``price * qty`` ignored the contract multiplier, so 1 ES read as ~$5k
not ~$250k), and the 6 FX families' multipliers were 100x under-scaled vs the
builder's uniform ``round(close*100)`` price scale. The band test below would
fail on the old FX values.
"""

from __future__ import annotations

import pytest

from sibyl.markets.base import Position, Side
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.risk.position_limits import LimitConfig, PositionLimitChecker
from sibyl.trading.signal import Signal


def _fut_signal(contract_id: str, qty: int, price_cents: int) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.BUY,
        quantity=qty,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
        domain="futures",
    )


class TestRegistryNotional:
    @pytest.fixture(scope="class")
    def reg(self) -> FuturesContractRegistry:
        return FuturesContractRegistry()

    @pytest.mark.parametrize(
        "root, price_cents, expected_cents",
        [
            ("ES", 500_000, 25_000_000),  # 5000 idx * $50  = $250k
            ("MES", 500_000, 2_500_000),  # 5000 idx * $5   = $25k
            ("CL", 8_000, 8_000_000),  # $80 * 1000 bbl  = $80k
            ("GC", 200_000, 20_000_000),  # $2000 * 100 oz  = $200k
            ("6E", 108, 13_500_000),  # 1.08 EUR/USD, EUR125k = $135k
            ("6B", 127, 7_937_500),  # 1.27, GBP62.5k       = $79,375
            ("6A", 66, 6_600_000),  # 0.66, AUD100k        = $66k
            ("6S", 113, 14_125_000),  # 1.13, CHF125k        = $141,250
        ],
    )
    def test_notional_correctness(
        self, reg: FuturesContractRegistry, root: str, price_cents: int, expected_cents: int
    ) -> None:
        assert reg.notional_cents(root, price_cents, 1) == expected_cents

    def test_quantity_scales(self, reg: FuturesContractRegistry) -> None:
        assert reg.notional_cents("ES", 500_000, 3) == 75_000_000

    def test_6j_unsupported_returns_none(self, reg: FuturesContractRegistry) -> None:
        # JPY/USD ~0.0067 collapses under round(close*100); notional is meaningless.
        assert reg.family("6J").notional_supported is False
        assert reg.notional_cents("6J", 1, 1) is None

    # Pre-existing discrepancies surfaced by the invariant (NOT from the FX fix):
    # HO/RB/ZL have a 10x point_value_cents typo (cosmetic — notional_cents uses
    # multiplier_cents, which is correct for them); ZM's multiplier_cents is ~100x
    # too large and is flagged notional_supported=false. Follow-up: verify each
    # against the actual yfinance quote scale before trading them.
    _PV_INCONSISTENT = {"HO", "RB", "ZL", "ZM"}

    def test_point_value_consistency(self, reg: FuturesContractRegistry) -> None:
        """point_value_cents == multiplier_cents * 100 for every CONSISTENT family.

        Strong drift lock: catches a one-sided edit (the exact failure mode that
        let the FX 100x error sit undetected). Documented exceptions in
        _PV_INCONSISTENT.
        """
        for root in reg.all_roots():
            if root in self._PV_INCONSISTENT:
                continue
            fam = reg.family(root)
            assert fam.point_value_cents == fam.multiplier_cents * 100, root

    def test_flagged_families_excluded_from_notional(self, reg: FuturesContractRegistry) -> None:
        """6J + ZM can't be sized reliably under the uniform price scale → notional
        returns None so the cap skips them rather than mis-sizing."""
        for root in ("6J", "ZM"):
            assert reg.family(root).notional_supported is False
            assert reg.notional_cents(root, 1000, 1) is None

    @pytest.mark.parametrize(
        "root, price_cents",
        [("6E", 108), ("6B", 127), ("6A", 66), ("6C", 73), ("6S", 113)],
    )
    def test_fx_notional_plausible_band(
        self, reg: FuturesContractRegistry, root: str, price_cents: int
    ) -> None:
        """Real CME FX contracts are ~$60k-150k. The OLD (100x-small) specs gave
        ~$1k here — this band fails on that regression."""
        notional = reg.notional_cents(root, price_cents, 1)
        assert notional is not None
        assert 50_000_00 <= notional <= 200_000_00, f"{root}: ${notional / 100:,.0f} out of band"


class TestFuturesNotionalCap:
    """Layer 1b — multiplier-aware gross-notional leverage backstop."""

    def test_within_cap_approved(self) -> None:
        # $1M bankroll, 3x cap = $3M. 1 ES = $250k → fine.
        checker = PositionLimitChecker(bankroll_cents=100_000_000)
        res = checker._check_futures_notional(_fut_signal("ESM26", 1, 500_000), [])
        assert res.approved and not res.reduced

    def test_oversized_blocked(self) -> None:
        # $10k bankroll, 3x cap = $30k. 1 ES = $250k → blocked (max_new=0).
        checker = PositionLimitChecker(bankroll_cents=1_000_000)
        res = checker._check_futures_notional(_fut_signal("ESM26", 1, 500_000), [])
        assert not res.approved
        assert res.layer == "futures_notional"

    def test_reduced_to_fit(self) -> None:
        # $1M bankroll, mult 1.0 = $1M cap. 1 ES = $250k → max 4 lots.
        checker = PositionLimitChecker(
            bankroll_cents=100_000_000,
            config=LimitConfig(max_futures_gross_notional_mult=1.0),
        )
        sig = _fut_signal("ESM26", 10, 500_000)
        res = checker._check_futures_notional(sig, [])
        assert res.approved and res.reduced
        assert sig.quantity == 4

    def test_existing_position_counts(self) -> None:
        checker = PositionLimitChecker(
            bankroll_cents=100_000_000,
            config=LimitConfig(max_futures_gross_notional_mult=1.0),
        )
        existing = [
            Position(contract_id="ESM26", side=Side.BUY, quantity=3, avg_entry_cents=500_000)
        ]
        sig = _fut_signal("ESM26", 5, 500_000)  # 3 held + 5 new = 8 * $250k = $2M > $1M
        res = checker._check_futures_notional(sig, existing)
        assert res.approved and res.reduced
        assert sig.quantity == 1  # 4 cap - 3 existing

    def test_non_futures_passthrough(self) -> None:
        checker = PositionLimitChecker(bankroll_cents=1_000_000)
        sig = Signal(
            contract_id="AAPL",
            side=Side.BUY,
            quantity=100,
            price_cents=18_000,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.8,
            strategy="test",
        )
        res = checker._check_futures_notional(sig, [])
        assert res.approved and not res.reduced

    def test_6j_passthrough_skipped(self) -> None:
        # 6J notional unsupported → cap skips it (backstop, not primary control).
        checker = PositionLimitChecker(bankroll_cents=1_000_000)
        res = checker._check_futures_notional(_fut_signal("6JM26", 9999, 1), [])
        assert res.approved and not res.reduced

    def test_check_integration_blocks_via_layer1b(self) -> None:
        # All naive layers wide open so only Layer 1b can bind.
        cfg = LimitConfig(
            max_position_pct=1.0,
            max_exposure_pct=1.0,
            max_correlation_pct=1.0,
            max_sector_pct=1.0,
            min_bankroll_reserve_pct=0.0,
            max_futures_gross_notional_mult=0.1,
        )
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        res = checker.check(_fut_signal("ESM26", 1, 500_000), [])
        assert not res.approved and res.layer == "futures_notional"


class TestConfigValidation:
    def test_leverage_mult_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="max_futures_gross_notional_mult"):
            LimitConfig(max_futures_gross_notional_mult=0.0)

    def test_leverage_mult_above_one_is_valid(self) -> None:
        # Deliberately NOT bound by the (0, 1] band (the trap that bit #789).
        cfg = LimitConfig(max_futures_gross_notional_mult=3.0)
        assert cfg.max_futures_gross_notional_mult == 3.0
